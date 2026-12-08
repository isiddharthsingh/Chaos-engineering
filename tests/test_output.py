"""--output: a path that cannot be written is a message, never a traceback."""

from __future__ import annotations

from pathlib import Path

import pytest

from chaosagent.output import write_report, write_text_file


def test_a_written_file_reports_no_problem(tmp_path: Path) -> None:
    path = tmp_path / "report.json"

    assert write_text_file(path, "{}") is None
    assert path.read_text() == "{}"


def test_an_unwritable_path_is_a_reason_not_an_exception(tmp_path: Path) -> None:
    path = tmp_path / "no-such-dir" / "report.json"

    problem = write_text_file(path, "{}")

    assert problem is not None and str(path) in problem
    assert "No such file or directory" in problem


def test_write_report_says_where_it_went(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "report.json"

    assert write_report(path, "{}") is True
    assert capsys.readouterr().out == f"report written to {path}\n"


def test_write_report_reports_a_failure_on_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert write_report(tmp_path, "{}", what="recommendation") is False  # a directory

    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.startswith(f"error: could not write {tmp_path}")
