"""Observe only explicit metadata editor actions in the Calibre GUI.

Calibre's Source API runs in a lookup worker and cannot see the selection or
library commit. These hooks stay in the GUI process and do not write book data.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from calibre_plugins.metadata_engine_feedback.capture import (
    FIELDS,
    changed_fields,
    language_scope,
    normalized_fields,
    plain,
    rank_candidates,
    resolve_provider_confirmation,
    same_value,
    selected_provider,
    snapshot,
    stable_event_key,
    widget_snapshot,
)
from qt.core import QEvent, QInputDialog, QObject, Qt

from calibre.constants import config_dir, numeric_version
from calibre.customize.ui import find_plugin
from calibre.gui2 import info_dialog
from calibre.gui2.actions import InterfaceAction


def utc_now():
    """Return the current timezone-aware event timestamp."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def source_connection():
    """Reuse the installed source plugin's configured server and bearer token."""
    plugin = find_plugin("Metadata Engine")
    if plugin is not None:
        url = str(plugin.prefs.get("base_url", "") or "").strip().rstrip("/")
        token = str(plugin.prefs.get("api_token", "") or "").strip()
        return url, token, ".".join(map(str, plugin.version))
    return "", "", None


def confirmed_provider(download, book):
    """Ask for a source only when Calibre dropped its identity in OPF."""
    provider = selected_provider(book)
    if provider != "calibre_merged_unknown":
        return resolve_provider_confirmation(book, None, False)
    from calibre.customize.ui import metadata_plugins

    names = sorted({plugin.name for plugin in metadata_plugins(["identify"])})
    unknown = "Merged / unknown"
    choice, accepted = QInputDialog.getItem(
        download,
        "Confirm metadata source",
        "Calibre may combine sources. Select one only if this result belongs to a single source:",
        [unknown, *names],
        0,
        False,
    )
    return resolve_provider_confirmation(book, choice, accepted)


class Outbox:
    """Small durable Calibre-side spool; retries preserve each event key."""

    def __init__(self, path):
        """Initialize the durable local feedback store or widget observer."""
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS pending (event_key text PRIMARY KEY, payload text NOT NULL, failure text)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS provenance (library_id text NOT NULL, book_id integer NOT NULL, field text NOT NULL, value text NOT NULL, provider text NOT NULL, PRIMARY KEY(library_id, book_id, field))"
            )

    def connect(self):
        """Open a short-lived SQLite connection with WAL enabled."""
        connection = sqlite3.connect(self.path, timeout=5)
        connection.execute("PRAGMA journal_mode=WAL")
        return connection

    def add(self, event):
        """Queue an event once under its stable key."""
        with self.connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO pending(event_key, payload) VALUES (?, ?)",
                (
                    event["event_key"],
                    json.dumps(event, ensure_ascii=False, sort_keys=True),
                ),
            )

    def pending(self):
        """Return events still awaiting delivery."""
        with self.connect() as db:
            return db.execute(
                "SELECT event_key, payload FROM pending WHERE failure IS NULL ORDER BY rowid LIMIT 20"
            ).fetchall()

    def delivered(self, key):
        """Remove a confirmed event from the outbox."""
        with self.connect() as db:
            db.execute("DELETE FROM pending WHERE event_key=?", (key,))

    def fail(self, key, reason):
        """Mark a rejected event for operator review."""
        with self.connect() as db:
            db.execute(
                "UPDATE pending SET failure=? WHERE event_key=?", (reason[:300], key)
            )

    def counts(self):
        """Count queued and rejected events for status."""
        with self.connect() as db:
            return db.execute("SELECT count(*), count(failure) FROM pending").fetchone()

    def remember(self, library_id, book_id, field, value, provider):
        """Remember the provider of an applied field value."""
        with self.connect() as db:
            db.execute(
                "INSERT INTO provenance(library_id,book_id,field,value,provider) VALUES (?,?,?,?,?) ON CONFLICT(library_id,book_id,field) DO UPDATE SET value=excluded.value,provider=excluded.provider",
                (
                    library_id,
                    book_id,
                    field,
                    json.dumps(plain(value), ensure_ascii=False, sort_keys=True),
                    provider,
                ),
            )

    def prior_provider(self, library_id, book_id, field, value):
        """Identify a previously applied value only when it still matches."""
        with self.connect() as db:
            row = db.execute(
                "SELECT value, provider FROM provenance WHERE library_id=? AND book_id=? AND field=?",
                (library_id, book_id, field),
            ).fetchone()
        if row and same_value(json.loads(row[0]), value):
            return row[1]
        return None


class TouchObserver(QObject):
    """Mark only widgets receiving owner input; programmatic writes stay excluded."""

    def __init__(self, dialog):
        """Initialize the durable local feedback store or widget observer."""
        super().__init__(dialog)
        self.dialog = dialog
        self.by_object = {}
        for field in FIELDS:
            widget = getattr(dialog, field, None)
            if widget is None:
                continue
            objects = [widget, *widget.findChildren(QObject)]
            for obj in objects:
                obj.installEventFilter(self)
                self.by_object[obj] = field

    def eventFilter(self, obj, event):  # noqa: N802 - Qt override
        """Notice explicit owner input on a tracked metadata widget."""
        if event.type() in {
            QEvent.Type.KeyPress,
            QEvent.Type.InputMethod,
            QEvent.Type.MouseButtonRelease,
        }:
            field = self.by_object.get(obj)
            if field:
                self.dialog._feedback_touched.add(field)
        return False


class FeedbackAction(InterfaceAction):
    """Observe explicit GUI metadata actions and deliver durable feedback."""

    name = "Metadata Engine Feedback"
    action_spec = (
        "Metadata feedback status",
        None,
        "Show pending feedback observations",
        None,
    )

    def genesis(self):
        """Create the outbox and background delivery loop."""
        self.outbox = Outbox(Path(config_dir) / "metadata_engine_feedback.sqlite3")
        self.connection = source_connection()
        self.rules = []
        self.qaction.triggered.connect(self.show_status)
        self.stop_worker = threading.Event()
        self.worker = threading.Thread(
            target=self.deliver_loop, name="metadata-feedback-delivery", daemon=True
        )
        self.worker.start()

    def initialization_complete(self):
        """Install GUI hooks after Calibre has initialized."""
        self.install_hooks()

    def show_status(self):
        """Display pending and rejected event counts."""
        pending, failed = self.outbox.counts()
        info_dialog(
            self.gui,
            "Metadata feedback",
            f"Pending observations: {pending}\nRejected observations: {failed}\nDatabase mirror: check Metadata Engine /health feedback status.",
            show=True,
        )

    def deliver_loop(self):
        """Retry queued observations and refresh scoped rules."""
        while not self.stop_worker.is_set():
            base, token, _ = self.connection
            if base:
                for key, body in self.outbox.pending():
                    headers = {
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                    }
                    if token:
                        headers["Authorization"] = "Bearer " + token
                    request = Request(
                        base + "/feedback/events",
                        data=body.encode("utf-8"),
                        headers=headers,
                        method="POST",
                    )
                    try:
                        with urlopen(request, timeout=8) as response:
                            response.read()
                        self.outbox.delivered(key)
                    except HTTPError as exc:
                        if 400 <= exc.code < 500 and exc.code not in {408, 429}:
                            self.outbox.fail(key, f"HTTP {exc.code}")
                        exc.close()
                        break
                    except (URLError, TimeoutError, OSError):
                        break
                try:
                    headers = {"Accept": "application/json"}
                    if token:
                        headers["Authorization"] = "Bearer " + token
                    with urlopen(
                        Request(base + "/feedback/rules", headers=headers), timeout=8
                    ) as response:
                        rules = json.load(response).get("rules", [])
                    if isinstance(rules, list):
                        self.rules = rules
                except (HTTPError, URLError, TimeoutError, OSError, ValueError):
                    pass
            self.stop_worker.wait(10)

    def library_id(self, dialog):
        """Return the stable Calibre library identity."""
        return str(dialog.db.library_id)

    def base_event(self, dialog, operation_id, kind, outcome):
        """Build common provenance fields for one Calibre action."""
        self.connection = source_connection()
        _base, _token, source_version = self.connection
        return {
            "operation_id": operation_id,
            "library_id": self.library_id(dialog),
            "book_id": int(dialog.book_id),
            "event_time": utc_now(),
            "event_type": kind,
            "outcome": outcome,
            "calibre_version": ".".join(map(str, numeric_version)),
            "plugin_version": source_version,
            "feedback_plugin_version": "0.1.0",
        }

    def record(self, dialog, operation_id, kind, outcome, **details):
        """Queue one event when the dialog identifies a real book."""
        if (
            dialog is None
            or not getattr(dialog, "db", None)
            or not getattr(dialog, "book_id", None)
        ):
            return
        event = {**self.base_event(dialog, operation_id, kind, outcome), **details}
        identity = {
            "operation_id": operation_id,
            "event_type": kind,
            "outcome": outcome,
            "library_id": event["library_id"],
            "book_id": event["book_id"],
            "details": details,
        }
        event["event_key"] = stable_event_key(operation_id, kind, identity)
        self.outbox.add(event)

    def install_hooks(self):
        """Wrap the narrow Calibre 9.15+ single-book workflow once per process."""
        from calibre.gui2.metadata.single import MetadataSingleDialogBase
        from calibre.gui2.metadata.single_download import (
            FullFetch,
            ResultsModel,
            ResultsView,
        )

        if getattr(MetadataSingleDialogBase, "_metadata_feedback_hooked", False):
            return
        action = self
        original_init = MetadataSingleDialogBase.__init__
        original_fetch = MetadataSingleDialogBase.fetch_metadata
        original_undo = MetadataSingleDialogBase.undo_fetch_metadata
        original_apply = MetadataSingleDialogBase.apply_changes
        original_reject = MetadataSingleDialogBase.reject
        original_selected = FullFetch.book_selected
        original_start = FullFetch.start
        original_results_found = FullFetch.identify_results_found
        original_show_results = ResultsView.show_results
        original_result_data = ResultsModel.data

        def init(dialog, *args, **kwargs):
            original_init(dialog, *args, **kwargs)
            dialog._feedback_touched = set()
            dialog._feedback_observer = TouchObserver(dialog)
            dialog._feedback_pending = None
            dialog._feedback_selected = None

        def book_selected(download, book, caches):
            result = original_selected(download, book, caches)
            parent = download.parent()
            operation_id = getattr(download, "_feedback_operation_id", None)
            if operation_id and parent and book is not None:
                provider, provenance_method = confirmed_provider(download, book)
                fields = {
                    field: plain(getattr(book, field, None))
                    for field in FIELDS
                    if not book.is_null(field)
                }
                if provider == "calibre_merged_unknown":
                    fields = {}
                parent._feedback_selected = {
                    "operation_id": operation_id,
                    "provider": provider,
                    "provenance_method": provenance_method,
                    "fields": normalized_fields(fields),
                    "identifiers": plain(getattr(book, "identifiers", {})),
                }
                action.record(
                    parent,
                    operation_id,
                    "source_selected",
                    "selected",
                    **{
                        key: value
                        for key, value in parent._feedback_selected.items()
                        if key != "operation_id"
                    },
                )
            return result

        def results_found(download):
            result = original_results_found(download)
            parent = download.parent()
            operation_id = getattr(download, "_feedback_operation_id", None)
            model = download.identify_widget.results_view.model()
            if operation_id and model is not None:
                for index, book in enumerate(getattr(model, "results", ())):
                    action.record(
                        parent,
                        operation_id,
                        "candidate_displayed",
                        "displayed",
                        provider=selected_provider(book),
                        candidate_index=index,
                        identifiers=plain(getattr(book, "identifiers", {})),
                    )
            return result

        def show_results(view, results):
            ranked = rank_candidates(list(results), action.rules)
            reordered = []
            for rank, (book, reasons) in enumerate(ranked):
                book._feedback_original_gui_rank = getattr(book, "gui_rank", rank)
                book._feedback_reasons = reasons
                book.gui_rank = rank
                reordered.append(book)
            return original_show_results(view, reordered)

        def result_data(model, index, role=...):
            if role == Qt.ItemDataRole.ToolTipRole and index.column() == 0:
                try:
                    book = model.results[index.row()]
                    reasons = getattr(book, "_feedback_reasons", ())
                    if reasons:
                        return "Learned feedback: " + "; ".join(
                            f"{r['scope']['field']} / {r['scope']['provider']}: {r['score_delta']:+.4f} "
                            f"({r['evidence']['books']} books, confidence {r['confidence']})"
                            for r in reasons
                        )
                except (IndexError, KeyError, TypeError):
                    pass
            return original_result_data(model, index, role)

        def start(download, *args, **kwargs):
            download._feedback_operation_id = uuid.uuid4().hex
            try:
                result = original_start(download, *args, **kwargs)
            except Exception:
                action.record(
                    download.parent(),
                    download._feedback_operation_id,
                    "operation_finished",
                    "failed",
                )
                raise
            from qt.core import QDialog

            if result != QDialog.DialogCode.Accepted:
                parent = download.parent()
                action.record(
                    parent,
                    download._feedback_operation_id,
                    "operation_finished",
                    "canceled",
                )
                if parent is not None:
                    parent._feedback_selected = None
            return result

        def fetch(dialog, *args, **kwargs):
            before_fetch = widget_snapshot(dialog)
            previous = dialog._feedback_pending
            if previous:
                action.record(
                    dialog, previous["operation_id"], "operation_finished", "canceled"
                )
                dialog._feedback_pending = None
            dialog._feedback_selected = None
            try:
                result = original_fetch(dialog, *args, **kwargs)
            except Exception:
                selected = dialog._feedback_selected
                if selected:
                    action.record(
                        dialog, selected["operation_id"], "operation_finished", "failed"
                    )
                raise
            selected = dialog._feedback_selected
            if selected and dialog.metadata_before_fetch is not None:
                dialog._feedback_pending = {
                    **selected,
                    "before_fetch": before_fetch,
                    "provider_snapshot": widget_snapshot(dialog),
                }
                dialog._feedback_touched.clear()
            return result

        def undo(dialog, *args, **kwargs):
            result = original_undo(dialog, *args, **kwargs)
            pending = dialog._feedback_pending
            if pending and dialog.metadata_before_fetch is None:
                action.record(
                    dialog, pending["operation_id"], "operation_finished", "canceled"
                )
                dialog._feedback_pending = None
            return result

        def reject(dialog, *args, **kwargs):
            pending = dialog._feedback_pending
            result = original_reject(dialog, *args, **kwargs)
            if pending and not dialog.isVisible():
                action.record(
                    dialog, pending["operation_id"], "operation_finished", "canceled"
                )
                dialog._feedback_pending = None
            return result

        def apply(dialog, *args, **kwargs):
            if dialog.db is None:
                return original_apply(dialog, *args, **kwargs)
            before = snapshot(dialog.db.get_metadata(dialog.book_id, index_is_id=True))
            visible = widget_snapshot(dialog)
            touched = set(dialog._feedback_touched)
            pending = dialog._feedback_pending
            operation_id = pending["operation_id"] if pending else uuid.uuid4().hex
            try:
                result = original_apply(dialog, *args, **kwargs)
            except Exception:
                if pending:
                    action.record(dialog, operation_id, "operation_finished", "failed")
                raise
            if not result:
                return result
            after = snapshot(dialog.db.get_metadata(dialog.book_id, index_is_id=True))
            if pending:
                provider = pending["provider"]
                candidate_fields = pending["fields"]
                preview = pending["provider_snapshot"]
                accepted = {
                    field: after[field]
                    for field in candidate_fields
                    if field in after
                    and field in preview
                    and field in pending["before_fetch"]
                    and not same_value(preview[field], pending["before_fetch"][field])
                    and same_value(after[field], preview[field])
                }
                action.record(
                    dialog,
                    operation_id,
                    "metadata_applied",
                    "completed",
                    provider=provider,
                    fields=accepted,
                    identifiers=after.get("identifiers", {}),
                    language=language_scope(after.get("languages")),
                )
                for field, value in accepted.items():
                    action.outbox.remember(
                        action.library_id(dialog),
                        dialog.book_id,
                        field,
                        value,
                        provider,
                    )
                corrections = changed_fields(preview, after, touched)
                corrections = {
                    field: {
                        **value,
                        "provenance": {
                            "provider": provider,
                            "stage": "download_preview",
                            "method": pending["provenance_method"],
                        },
                    }
                    for field, value in corrections.items()
                    if field in candidate_fields
                    and same_value(visible.get(field), value["after"])
                }
                if corrections:
                    action.record(
                        dialog,
                        operation_id,
                        "manual_correction",
                        "completed",
                        changes=corrections,
                        language=language_scope(after.get("languages")),
                    )
                action.record(dialog, operation_id, "operation_finished", "completed")
                dialog._feedback_pending = None
            else:
                corrections = {
                    field: change
                    for field, change in changed_fields(before, after, touched).items()
                    if same_value(visible.get(field), change["after"])
                }
                for field, change in corrections.items():
                    provider = action.outbox.prior_provider(
                        action.library_id(dialog),
                        dialog.book_id,
                        field,
                        change["before"],
                    )
                    if provider:
                        change["provenance"] = {
                            "provider": provider,
                            "stage": "applied_book",
                        }
                    action.outbox.remember(
                        action.library_id(dialog),
                        dialog.book_id,
                        field,
                        change["after"],
                        "owner_manual",
                    )
                if corrections:
                    action.record(
                        dialog,
                        operation_id,
                        "manual_correction",
                        "completed",
                        changes=corrections,
                        language=language_scope(after.get("languages")),
                    )
                    action.record(
                        dialog, operation_id, "operation_finished", "completed"
                    )
            dialog._feedback_touched.clear()
            return result

        MetadataSingleDialogBase.__init__ = init
        MetadataSingleDialogBase.fetch_metadata = fetch
        MetadataSingleDialogBase.undo_fetch_metadata = undo
        MetadataSingleDialogBase.apply_changes = apply
        MetadataSingleDialogBase.reject = reject
        FullFetch.book_selected = book_selected
        FullFetch.identify_results_found = results_found
        FullFetch.start = start
        ResultsView.show_results = show_results
        ResultsModel.data = result_data
        MetadataSingleDialogBase._metadata_feedback_hooked = True
