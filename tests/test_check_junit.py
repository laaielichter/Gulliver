"""gulliver check --format junit."""

from __future__ import annotations

import xml.etree.ElementTree as ET

from gulliver.checks_report import render_junit
from gulliver.cli import main


def test_check_junit_passed_and_failed_and_escaping(tmp_path, demo_db, state, capsys):
    out = tmp_path / "checks.xml"
    assert main(["--dsn", demo_db, "check", "events", "--unique", "user_id",
                 "--accepted", "event_type=x<&y", "--format", "junit", "-o", str(out)]) == 4
    text = out.read_text(encoding="utf-8")
    root = ET.fromstring(text)
    suites = root.findall("testsuite")
    assert [s.get("name") for s in suites] == ["events"]
    assert suites[0].get("failures") == "2"
    assert suites[0].find("testcase/failure") is not None
    assert "&lt;" in text and "&amp;" in text
    assert capsys.readouterr().out == ""

    assert main(["--dsn", demo_db, "check", "events", "--unique", "event_id", "--format", "junit"]) == 0
    root = ET.fromstring(capsys.readouterr().out)
    assert root.find("testsuite").get("failures") == "0"


def test_check_all_junit_writes_one_suite_per_target(tmp_path, demo_db, state, capsys):
    from pathlib import Path

    db = Path(demo_db).as_posix()
    (tmp_path / "gulliver.toml").write_text(
        f'default_connection = "demo"\n[connections.demo]\nengine = "duckdb"\npath = "{db}"\n'
        '\n[checks.events_check]\ntarget = "events"\nunique = ["event_id"]\n'
        '\n[checks.users_check]\ntarget = "users"\nunique = ["user_id"]\n', encoding="utf-8")
    out = tmp_path / "all.xml"
    assert main(["check", "--all", "--format", "junit", "-o", str(out)]) == 0
    root = ET.fromstring(out.read_text(encoding="utf-8"))
    assert [s.get("name") for s in root.findall("testsuite")] == ["events_check", "users_check"]
    assert all(s.get("failures") == "0" for s in root.findall("testsuite"))


def test_check_junit_warned_check_is_not_a_failure():
    result = {"target": "events", "status": "ok",
              "checks": [{"check": "row_count", "rows": 10, "passed": True, "warned": True}]}
    root = ET.fromstring(render_junit(result))
    case = root.find("testsuite/testcase")
    assert case.find("failure") is None and case.find("system-out") is not None
    assert root.get("failures") == "0"
