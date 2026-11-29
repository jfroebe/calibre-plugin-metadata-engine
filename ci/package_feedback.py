"""Build the separately installed Calibre GUI feedback companion."""

from __future__ import annotations

import ast
import hashlib
import json
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "feedback_gui"
OUTPUT = ROOT / "Calibre-Metadata-Feedback.zip"
FILES = (
    "__init__.py",
    "ui.py",
    "capture.py",
    "plugin-import-name-metadata_engine_feedback.txt",
)


def build():
    """Build a deterministic source-exact GUI companion ZIP."""
    for name in FILES:
        if name.endswith(".py"):
            ast.parse((SOURCE / name).read_text(encoding="utf-8"), filename=name)
    with zipfile.ZipFile(OUTPUT, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in FILES:
            entry = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, (SOURCE / name).read_bytes())
    return {
        "artifact": OUTPUT.name,
        "sha256": hashlib.sha256(OUTPUT.read_bytes()).hexdigest(),
    }


if __name__ == "__main__":
    print(json.dumps(build()))
