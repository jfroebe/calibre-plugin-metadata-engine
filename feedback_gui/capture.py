"""Small, testable snapshots for the Calibre GUI feedback hooks."""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime

FIELDS = (
    "title",
    "authors",
    "publisher",
    "pubdate",
    "comments",
    "languages",
    "tags",
    "series",
    "series_index",
    "identifiers",
)


def stable_event_key(operation_id, kind, identity):
    """Deduplicate repeated callbacks for the same action and operation."""
    marker = hashlib.sha256(
        json.dumps(identity, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:24]
    return f"{operation_id}:{kind}:{marker}"


def plain(value):
    """Preserve exact editable values while making dates JSON serializable."""
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    if isinstance(value, dict):
        return {str(key): plain(item) for key, item in value.items()}
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def snapshot(metadata):
    """Read only fields that the metadata editor can persist."""
    return {field: plain(getattr(metadata, field, None)) for field in FIELDS}


def widget_snapshot(dialog):
    """Read the editor's visible values before its database commit."""
    return {
        field: plain(getattr(dialog, field).current_val)
        for field in FIELDS
        if hasattr(dialog, field)
    }


def changed_fields(before, after, explicitly_touched):
    """Exclude Calibre-generated changes to widgets the owner never touched."""
    return {
        field: {"before": before[field], "after": after[field]}
        for field in explicitly_touched & before.keys() & after.keys()
        if before[field] != after[field]
    }


def provider_preview_fields(candidate_fields, before_fetch, preview):
    """Keep fields the chosen provider actually changed in the editor."""
    return {
        field: preview[field]
        for field in candidate_fields
        if field in preview
        and field in before_fetch
        and not same_value(preview[field], before_fetch[field])
    }


def selected_provider(book):
    """Do not invent provenance for Calibre's cross-source merged results."""
    plugin = getattr(book, "identify_plugin", None)
    return (
        str(plugin.name)
        if plugin is not None and getattr(plugin, "name", None)
        else "calibre_merged_unknown"
    )


def resolve_provider_confirmation(book, choice, accepted):
    """Attribute OPF results only when their provider was explicitly confirmed."""
    provider = selected_provider(book)
    if provider != "calibre_merged_unknown":
        return provider, "calibre_source"
    if accepted and choice and choice != "Merged / unknown":
        return str(choice), "owner_confirmed"
    return "calibre_merged_unknown", "unverified"


def normalized_fields(fields):
    """Remove absent values; a display-only candidate never reaches this helper."""
    return {
        key: value for key, value in fields.items() if value not in (None, "", [], {})
    }


def same_value(a, b):
    """Compare JSON-safe field values without changing their types."""
    return json.dumps(plain(a), sort_keys=True) == json.dumps(plain(b), sort_keys=True)


def correction_details(
    before, after, visible, touched, candidate_fields, provider, method, prior_provider
):
    """Keep every owner-edited field, with prior source only when established."""
    corrections = {}
    for field, change in changed_fields(before, after, touched).items():
        if not same_value(visible.get(field), change["after"]):
            continue
        if field in candidate_fields:
            change["provenance"] = {
                "provider": provider,
                "stage": "download_preview",
                "method": method,
            }
        else:
            previous = prior_provider(field, change["before"])
            if previous:
                change["provenance"] = {
                    "provider": previous,
                    "stage": "applied_book",
                }
        corrections[field] = change
    return corrections


def language_scope(value):
    """Use the same narrow language context in Calibre and the engine."""
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    code = str(value or "und").casefold()
    return {
        "eng": "en",
        "fra": "fr",
        "fre": "fr",
        "deu": "de",
        "ger": "de",
        "spa": "es",
        "ita": "it",
    }.get(code, code)


def rank_candidates(books, rules):
    """Use only repeated, scoped rules; return explanations without changing fields."""
    indexed = []
    for book in books:
        provider = selected_provider(book).casefold()
        values = snapshot(book)
        language = language_scope(values.get("languages"))
        reasons = []
        for rule in rules:
            scope = rule.get("scope", {})
            field = scope.get("field")
            if (
                rule.get("active", True)
                and scope.get("provider") == provider
                and scope.get("language") == language
                and field in values
                and values[field] not in (None, "", [], {})
                and rule.get("evidence", {}).get("books", 0) >= 3
            ):
                reasons.append(rule)
        adjustment = max(
            -2.0,
            min(2.0, sum(float(rule.get("score_delta", 0)) * 50 for rule in reasons)),
        )
        indexed.append(
            (
                float(getattr(book, "gui_rank", len(indexed))) - adjustment,
                len(indexed),
                book,
                reasons,
            )
        )
    indexed.sort(key=lambda row: (row[0], row[1]))
    return [(book, reasons) for _, _, book, reasons in indexed]
