"""Unreadable `-f/--file` paths must give a clean status:error, never a traceback (issue #250)."""

import json

import pytest

from gulliver.cli import main


@pytest.mark.parametrize("command", ["lint", "preflight", "translate", "incremental", "fix"])
@pytest.mark.parametrize("as_json", [True, False])
def test_missing_sql_file_reports_error(command, as_json, state, capsys):
    args = [command, "-f", "models/does_not_exist.sql"]
    if command == "translate":
        args += ["--to", "bigquery"]
    if as_json:
        args.append("--json")

    assert main(args) == 1
    out = capsys.readouterr()
    if as_json:
        data = json.loads(out.out)
        assert data["status"] == "error"
        assert "models/does_not_exist.sql" in data["error"]
        assert data["next_step"] == "Check the arguments."
    else:
        assert "models/does_not_exist.sql" in out.out
    assert "Traceback" not in out.err


@pytest.mark.parametrize("as_json", [True, False])
def test_sql_file_path_is_a_folder_reports_error(as_json, state, capsys, tmp_path):
    folder = tmp_path / "models"
    folder.mkdir()
    args = ["lint", "-f", str(folder)]
    if as_json:
        args.append("--json")

    assert main(args) == 1
    out = capsys.readouterr()
    if as_json:
        data = json.loads(out.out)
        assert data["status"] == "error"
        assert str(folder) in data["error"]
    else:
        assert str(folder) in out.out
    assert "Traceback" not in out.err


def test_unreadable_sql_file_reports_error_on_os_error(state, capsys, tmp_path, monkeypatch):
    """A path that exists but cannot be read (e.g. PermissionError on Windows)
    must also become a clean status:error. Force OSError so this is platform
    independent and does not depend on running as a non-root user."""
    sql = tmp_path / "blocked.sql"
    sql.write_text("select 1", encoding="utf-8")
    from pathlib import Path

    real_read_text = Path.read_text

    def deny_read(self, *a, **kw):
        if self == sql:
            raise PermissionError(13, "Permission denied", str(self))
        return real_read_text(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", deny_read)
    assert main(["lint", "-f", str(sql), "--json"]) == 1
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["status"] == "error"
    assert str(sql) in data["error"]
    assert "Traceback" not in captured.err
