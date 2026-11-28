"""Exercise installed feedback hooks with real Calibre widgets and a test library."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from calibre.customize.ui import find_plugin
from calibre.db.legacy import LibraryDatabase
from calibre.gui2 import Application
from calibre.gui2.metadata.single import MetadataSingleDialog
from qt.core import QApplication, QEvent, QKeyEvent, QLineEdit, Qt


def main() -> None:
    """Make one owner keyboard edit and capture its durable feedback event."""
    app = Application([])
    assert find_plugin("Metadata Engine Feedback") is not None
    from calibre_plugins.metadata_engine_feedback.ui import (
        FeedbackAction,
        Outbox,
        source_connection,
    )

    library = Path(os.environ["CALIBRE_FEEDBACK_TEST_LIBRARY"])
    outbox_path = Path(os.environ["CALIBRE_FEEDBACK_TEST_OUTBOX"])
    book_id = int(os.environ["CALIBRE_FEEDBACK_TEST_BOOK_ID"])
    before_title = os.environ["CALIBRE_FEEDBACK_TEST_BEFORE"]
    after_title = os.environ["CALIBRE_FEEDBACK_TEST_AFTER"]
    database = LibraryDatabase(str(library))
    action = FeedbackAction.__new__(FeedbackAction)
    action.outbox = Outbox(outbox_path)
    action.rules = []
    action.outbox.remember(
        str(database.library_id), book_id, "title", before_title, "Amazon"
    )
    action.install_hooks()

    dialog = MetadataSingleDialog(database)
    dialog.set_current_callback = None
    dialog.current_row = 0
    dialog.id_list = [book_id]
    dialog(book_id)
    dialog.show()
    app.processEvents()
    editor = (
        dialog.title
        if isinstance(dialog.title, QLineEdit)
        else dialog.title.findChild(QLineEdit)
    )
    if editor is None:
        raise AssertionError("Calibre title editor has no line edit")
    editor.setFocus()
    editor.selectAll()
    for character in after_title:
        QApplication.sendEvent(
            editor,
            QKeyEvent(
                QEvent.Type.KeyPress,
                0,
                Qt.KeyboardModifier.NoModifier,
                character,
            ),
        )
        QApplication.sendEvent(
            editor,
            QKeyEvent(
                QEvent.Type.KeyRelease,
                0,
                Qt.KeyboardModifier.NoModifier,
                character,
            ),
        )
    app.processEvents()
    if not dialog.apply_changes():
        raise AssertionError("Calibre did not commit the manual title edit")
    stored = database.get_metadata(book_id, index_is_id=True)
    if stored.title != after_title:
        raise AssertionError(f"Unexpected committed title: {stored.title!r}")
    pending = [json.loads(body) for _key, body in action.outbox.pending()]
    corrections = [e for e in pending if e["event_type"] == "manual_correction"]
    if len(corrections) != 1:
        raise AssertionError(f"Expected one GUI correction: {pending!r}")
    change = corrections[0]["changes"]
    if change != {
        "title": {
            "before": before_title,
            "after": after_title,
            "provenance": {"provider": "Amazon", "stage": "applied_book"},
        }
    }:
        raise AssertionError(f"Unexpected field feedback: {change!r}")
    event_file = os.environ.get("CALIBRE_FEEDBACK_TEST_EVENT_FILE")
    if event_file:
        Path(event_file).write_text(json.dumps(corrections[0], indent=2) + "\n")
    engine_url = os.environ.get("CALIBRE_FEEDBACK_TEST_ENGINE_URL")
    if engine_url:
        action.connection = source_connection()
        if action.connection[0] != engine_url:
            raise AssertionError(
                "Installed source plugin has the wrong test engine URL"
            )
        action.stop_worker = threading.Event()
        worker = threading.Thread(target=action.deliver_loop, daemon=True)
        worker.start()
        try:
            for _ in range(100):
                if action.outbox.counts() == (0, 0):
                    break
                time.sleep(0.1)
            else:
                raise AssertionError("GUI feedback did not reach the test engine")
        finally:
            action.stop_worker.set()
            worker.join(timeout=3)
    print(
        "CALIBRE_GUI_FEEDBACK_PASS "
        + json.dumps({"book_id": book_id, "event_key": corrections[0]["event_key"]})
    )
    dialog.hide()
    database.close()


if __name__ == "__main__":
    main()
