"""Regression coverage for field-scoped feedback and the companion artifact."""

import importlib.util
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "feedback_capture", ROOT / "feedback_gui/capture.py"
)
capture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(capture)
package_spec = importlib.util.spec_from_file_location(
    "feedback_package", ROOT / "ci/package_feedback.py"
)
package = importlib.util.module_from_spec(package_spec)
package_spec.loader.exec_module(package)


class FeedbackCaptureTests(unittest.TestCase):
    """Exercise scoped GUI feedback extraction and artifact integrity."""

    def test_only_touched_changed_field_is_correction(self):
        """Record only a changed field that received owner input."""
        before = {"title": "Amazon title", "publisher": "Old publisher"}
        after = {"title": "Owner title", "publisher": "New publisher"}
        self.assertEqual(
            capture.changed_fields(before, after, {"title"}),
            {
                "title": {"before": "Amazon title", "after": "Owner title"},
            },
        )
        self.assertEqual(capture.changed_fields(before, before, {"title"}), {})

    def test_edit_after_download_keeps_fields_outside_provider_result(self):
        """Preserve owner edits and their own prior source, even if not downloaded."""
        before = {
            "title": "Amazon title",
            "publisher": "Earlier publisher",
            "tags": ["unchanged"],
        }
        after = {
            "title": "Owner title",
            "publisher": "Owner publisher",
            "tags": ["automated"],
        }
        corrections = capture.correction_details(
            before,
            after,
            after,
            {"title", "publisher"},
            {"title": "Amazon title"},
            "Amazon",
            "owner_confirmed",
            lambda field, value: "Goodreads" if field == "publisher" else None,
        )
        self.assertEqual(set(corrections), {"title", "publisher"})
        self.assertEqual(corrections["title"]["before"], "Amazon title")
        self.assertEqual(corrections["title"]["after"], "Owner title")
        self.assertEqual(
            corrections["title"]["provenance"],
            {
                "provider": "Amazon",
                "stage": "download_preview",
                "method": "owner_confirmed",
            },
        )
        self.assertEqual(
            corrections["publisher"]["provenance"],
            {"provider": "Goodreads", "stage": "applied_book"},
        )

    def test_unchanged_provider_field_keeps_prior_source(self):
        """Do not attribute an unchanged download field to the new provider."""
        baseline = {"title": "Original", "publisher": "Earlier publisher"}
        preview = {"title": "Amazon title", "publisher": "Earlier publisher"}
        fields = capture.provider_preview_fields(
            {"title": "Amazon title", "publisher": "Earlier publisher"},
            baseline,
            preview,
        )
        self.assertEqual(fields, {"title": "Amazon title"})
        after = {"title": "Owner title", "publisher": "Owner publisher"}
        corrections = capture.correction_details(
            preview,
            after,
            after,
            {"title", "publisher"},
            fields,
            "Amazon",
            "owner_confirmed",
            lambda field, value: "Goodreads" if field == "publisher" else None,
        )
        self.assertEqual(
            corrections["publisher"]["provenance"],
            {"provider": "Goodreads", "stage": "applied_book"},
        )
        self.assertEqual(corrections["title"]["provenance"]["provider"], "Amazon")

    def test_merged_candidate_has_unknown_provenance(self):
        """Avoid inventing a source for Calibre merged candidates."""
        self.assertEqual(
            capture.selected_provider(SimpleNamespace()), "calibre_merged_unknown"
        )

    def test_opf_provider_needs_explicit_confirmation(self):
        """Keep merged results unknown unless the owner confirms one source."""
        book = SimpleNamespace()
        self.assertEqual(
            capture.resolve_provider_confirmation(book, "Amazon", False),
            ("calibre_merged_unknown", "unverified"),
        )
        self.assertEqual(
            capture.resolve_provider_confirmation(book, "Merged / unknown", True),
            ("calibre_merged_unknown", "unverified"),
        )
        self.assertEqual(
            capture.resolve_provider_confirmation(book, "Amazon", True),
            ("Amazon", "owner_confirmed"),
        )

    def test_repeated_gui_callback_keeps_event_key(self):
        """Keep one key when the same selected candidate callback repeats."""
        details = {"provider": "Amazon", "fields": {"title": "The Book"}}
        first = capture.stable_event_key("operation-1", "source_selected", details)
        self.assertEqual(
            first,
            capture.stable_event_key("operation-1", "source_selected", dict(details)),
        )
        self.assertNotEqual(
            first, capture.stable_event_key("operation-2", "source_selected", details)
        )

    def test_scoped_ranking_explains_and_preserves_fields(self):
        """Rank matching candidates without rewriting their metadata."""
        amazon = SimpleNamespace(
            title="Amazon",
            languages=["eng"],
            gui_rank=0,
            identify_plugin=SimpleNamespace(name="Amazon"),
        )
        engine = SimpleNamespace(
            title="Engine",
            languages=["eng"],
            gui_rank=1,
            identify_plugin=SimpleNamespace(name="Metadata Engine"),
        )
        rule = {
            "scope": {
                "provider": "metadata engine",
                "field": "title",
                "language": "en",
            },
            "evidence": {"books": 4},
            "score_delta": 0.03,
            "active": True,
        }
        ordered = capture.rank_candidates([amazon, engine], [rule])
        self.assertIs(ordered[0][0], engine)
        self.assertEqual(ordered[0][1], [rule])
        self.assertEqual(amazon.title, "Amazon")
        self.assertEqual(engine.title, "Engine")

    def test_companion_zip_is_source_exact_and_reproducible(self):
        """Require stable bytes and the complete Calibre namespace marker."""
        first = package.build()
        contents = first["sha256"]
        self.assertEqual(package.build()["sha256"], contents)
        with zipfile.ZipFile(package.OUTPUT) as archive:
            self.assertEqual(set(archive.namelist()), set(package.FILES))
            for name in package.FILES:
                self.assertEqual(
                    archive.read(name), (package.SOURCE / name).read_bytes()
                )


if __name__ == "__main__":
    unittest.main()
