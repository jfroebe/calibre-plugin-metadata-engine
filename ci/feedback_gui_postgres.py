"""Qualify real Calibre GUI corrections against a disposable PostgreSQL engine."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

import psycopg
from run_runtime import command, engine, executable


def main() -> None:
    """Edit three test books, inspect durable evidence, and protect a local mirror edit."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--calibre-bin", type=Path, required=True)
    parser.add_argument("--engine-root", type=Path, required=True)
    parser.add_argument("--bootstrap", type=Path, required=True)
    parser.add_argument("--source-zip", type=Path, required=True)
    parser.add_argument("--feedback-zip", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    if not os.environ.get("CALIBRE_TEST_PG_DSN"):
        raise RuntimeError("A disposable loopback PostgreSQL service is required")
    report = args.report.resolve()
    report.mkdir(parents=True, exist_ok=True)
    binary = args.calibre_bin.resolve()
    tools = {
        name: executable(binary, name)
        for name in ("calibre-debug", "calibre-customize", "calibredb")
    }
    token = "disposable-calibre-feedback-token"
    opener = build_opener(ProxyHandler({}))
    with tempfile.TemporaryDirectory(prefix="calibre-feedback-pg-") as tmp:
        work = Path(tmp)
        engine_work = work / "engine"
        engine_work.mkdir()
        mirror = work / "METADATA.md"
        os.environ.update(
            CALIBRE_TEST_FEEDBACK_TOKEN=token,
            METADATA_ENGINE_FEEDBACK_BOOTSTRAP_PATH=str(args.bootstrap.resolve()),
            METADATA_ENGINE_FEEDBACK_MIRROR_PATH=str(mirror),
        )
        env = os.environ.copy()
        for key in list(env):
            if key.lower().endswith("_proxy"):
                env.pop(key)
        env["QT_QPA_PLATFORM"] = "offscreen"
        env["CALIBRE_CONFIG_DIRECTORY"] = str(work / "config")
        env["CALIBRE_CACHE_DIRECTORY"] = str(work / "cache")
        (work / "config").mkdir()
        (work / "cache").mkdir()
        library = work / "library"
        outbox = work / "feedback-outbox.sqlite3"
        command(
            [tools["calibre-customize"], "-a", str(args.source_zip.resolve())],
            env,
            report,
            "install-source",
        )
        command(
            [tools["calibre-customize"], "-a", str(args.feedback_zip.resolve())],
            env,
            report,
            "install-feedback",
        )
        with engine(args.engine_root.resolve(), engine_work, report) as (url, _):
            for _ in range(100):
                with opener.open(url + "/health", timeout=2) as response:
                    status = json.load(response)["feedback"]
                if status["ready"] and status["mirror"] == "current":
                    break
                import time

                time.sleep(0.1)
            else:
                raise AssertionError(f"Feedback engine was not ready: {status!r}")
            configure = (
                "from calibre.customize.ui import metadata_plugins; "
                "p=next(p for p in metadata_plugins(('identify', 'cover')) "
                'if p.name=="Metadata Engine"); '
                f'p.prefs["base_url"]={url!r}; '
                f'p.prefs["api_token"]={token!r}'
            )
            command(
                [tools["calibre-debug"], "-c", configure],
                env,
                report,
                "configure-source",
            )

            def feedback_rules():
                with opener.open(url + "/feedback/rules", timeout=5) as response:
                    return json.load(response)["rules"]

            events = []
            for number in range(1, 4):
                before = f"Provider title {number}"
                after = f"Owner title {number}"
                book = work / f"book-{number}.txt"
                book.write_text("Disposable feedback test book.\n", encoding="utf-8")
                added = command(
                    [
                        tools["calibredb"],
                        "--with-library",
                        str(library),
                        "add",
                        "--title",
                        before,
                        str(book),
                    ],
                    env,
                    report,
                    f"add-{number}",
                )
                match = re.search(r"Added book ids:\s*(\d+)", added)
                if not match:
                    raise AssertionError(f"Calibre did not return a book ID: {added!r}")
                event_file = work / f"event-{number}.json"
                probe_env = {
                    **env,
                    "CALIBRE_FEEDBACK_TEST_LIBRARY": str(library),
                    "CALIBRE_FEEDBACK_TEST_OUTBOX": str(outbox),
                    "CALIBRE_FEEDBACK_TEST_BOOK_ID": match.group(1),
                    "CALIBRE_FEEDBACK_TEST_BEFORE": before,
                    "CALIBRE_FEEDBACK_TEST_AFTER": after,
                    "CALIBRE_FEEDBACK_TEST_EVENT_FILE": str(event_file),
                    "CALIBRE_FEEDBACK_TEST_ENGINE_URL": url,
                }
                result = command(
                    [
                        tools["calibre-debug"],
                        "-e",
                        str(Path(__file__).with_name("feedback_gui_probe.py")),
                    ],
                    probe_env,
                    report,
                    f"gui-edit-{number}",
                )
                if "CALIBRE_GUI_FEEDBACK_PASS" not in result:
                    raise AssertionError("GUI probe did not report a committed edit")
                events.append(json.loads(event_file.read_text()))
                rules = feedback_rules()
                if number < 3 and rules:
                    raise AssertionError(
                        "A rule appeared below the three-book threshold"
                    )
            rules = feedback_rules()
            if len(rules) != 1:
                raise AssertionError(f"Expected one scoped rule: {rules!r}")
            rule = rules[0]
            if rule["scope"] != {
                "provider": "amazon",
                "field": "title",
                "language": "und",
            } or rule["evidence"] != {
                "books": 3,
                "selected": 0,
                "applied": 0,
                "corrected": 3,
            }:
                raise AssertionError(f"Unexpected derived rule: {rule!r}")
            database = (
                "calibre_" + hashlib.sha256(str(engine_work).encode()).hexdigest()[:16]
            )
            dsn = os.environ["CALIBRE_TEST_PG_DSN"].replace(
                "dbname=postgres", f"dbname={database}"
            )
            with psycopg.connect(dsn) as connection:
                count = connection.execute(
                    "SELECT count(*) FROM metadata_engine_evidence.feedback_events"
                ).fetchone()[0]
                stored = connection.execute(
                    "SELECT payload FROM metadata_engine_evidence.feedback_events WHERE payload->>'event_type'='manual_correction'"
                ).fetchall()
                policy = connection.execute(
                    "SELECT revision, mirror_digest FROM metadata_engine_evidence.feedback_policy WHERE rule_id='calibre-metadata-feedback'"
                ).fetchone()
            if count != 6 or len(stored) != 3 or not policy[1]:
                raise AssertionError(
                    "GUI events or mirror verification missing in PostgreSQL"
                )
            if not all(
                row[0]["changes"]["title"]["before"] == f"Provider title {i}"
                for i, row in enumerate(
                    sorted(stored, key=lambda row: row[0]["book_id"]), 1
                )
            ):
                raise AssertionError("PostgreSQL lost exact prior field values")
            original_mirror = mirror.read_text(encoding="utf-8")
            if (
                "database-rule-id: calibre-metadata-feedback" not in original_mirror
                or rule["rule_id"] not in original_mirror
            ):
                raise AssertionError(
                    "Generated mirror lacks its policy or learned rule"
                )

            def retry(event):
                request = Request(
                    url + "/feedback/events",
                    data=json.dumps(event).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": "Bearer " + token,
                    },
                    method="POST",
                )
                with opener.open(request, timeout=10) as response:
                    return json.load(response)

            if retry(events[0])["status"] != "duplicate":
                raise AssertionError("GUI event retry was not idempotent")
            with psycopg.connect(dsn) as connection:
                repeated = connection.execute(
                    "SELECT count(*) FROM metadata_engine_evidence.feedback_events"
                ).fetchone()[0]
            if repeated != count:
                raise AssertionError("Retry inflated PostgreSQL evidence")
            mirror.write_text(
                original_mirror + "\nLocal operator edit\n", encoding="utf-8"
            )
            conflict = retry(events[0])
            if "conflict" not in conflict["mirror"]:
                raise AssertionError(f"Mirror conflict was not reported: {conflict!r}")
            if not mirror.read_text(encoding="utf-8").endswith("Local operator edit\n"):
                raise AssertionError("Local mirror edit was overwritten")
            result = {
                "status": "passed",
                "book_ids": [event["book_id"] for event in events],
                "events": count,
                "rule_id": rule["rule_id"],
                "rule_revision": rule["revision"],
                "rule_evidence": rule["evidence"],
                "policy_revision": policy[0],
                "mirror": "current_then_conflict_preserved",
                "source_sha": os.environ.get("CALIBRE_SOURCE_SHA"),
                "engine_sha": os.environ.get("CALIBRE_ENGINE_SHA"),
                "docker_sha": os.environ.get("GITHUB_SHA"),
            }
            report.joinpath("feedback-gui-postgres.json").write_text(
                json.dumps(result, indent=2) + "\n", encoding="utf-8"
            )
            print("FEEDBACK_GUI_POSTGRES_PASS " + json.dumps(result))


if __name__ == "__main__":
    main()
