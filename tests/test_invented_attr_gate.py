"""TEST-NO-INVENTED-ATTR: fixtures for scripts/quality/check_invented_attrs.py."""

from pathlib import Path

import pytest

from scripts.quality import check_invented_attrs as gate


def _run(tmp_path: Path, source: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    (tmp_path / "test_fixture.py").write_text(source, encoding="utf-8")
    code: int = gate.main(["--root", str(tmp_path), "test_fixture.py"])
    return code, capsys.readouterr().out


@pytest.mark.parametrize(
    "source",
    [
        'monkeypatch.setattr(orchestrator, "get_db", fake, raising=False)',
        'monkeypatch.setattr("src.orchestrator.get_db", fake, raising=False)',
        'monkeypatch.delattr(orchestrator, "get_db", raising=False)',
        'monkeypatch.delattr(orchestrator, "get_db", False)',
        'monkeypatch.setattr(orchestrator, "get_db", fake, False)',
        'monkeypatch.setattr(orchestrator, "get_db", fake, raising=flag)',
        'monkeypatch.setattr(orchestrator, "get_db", fake, **{"raising": False})',
        'from unittest.mock import patch\npatch("src.orchestrator.get_db", create=True)',
        'from unittest import mock\nmock.patch.object(orchestrator, "get_db", create=True)',
        'mocker.patch("src.orchestrator.get_db", create=True)',
    ],
)
def test_defect_is_rejected(
    tmp_path: Path, source: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = _run(tmp_path, source, capsys)
    assert code == 1
    assert "VIOLATION TEST-NO-INVENTED-ATTR test_fixture.py:" in out


@pytest.mark.parametrize(
    "source",
    [
        'monkeypatch.setattr(orchestrator, "get_db", fake)',
        'monkeypatch.setattr(orchestrator, "get_db", fake, raising=True)',
        'monkeypatch.delenv("DASHBOARD_URL", raising=False)',
        'monkeypatch.delitem(os.environ, "DASHBOARD_URL", raising=False)',
        'setattr(namespace, "invented", 1)',
        "store.save(create=True)",
        'from unittest.mock import patch\npatch("src.orchestrator.get_db", create=False)',
        '"""monkeypatch.setattr(a, "b", c, raising=False)"""',
        "# invented-attr-ok: signal.SIGKILL does not exist on Windows\n"
        'monkeypatch.setattr(signal, "SIGKILL", 9, raising=False)',
        'monkeypatch.setattr(\n    signal, "SIGKILL", 9,\n'
        "    raising=False,  # invented-attr-ok: signal.SIGKILL is absent on Windows\n)",
    ],
)
def test_legitimate_near_match_is_accepted(
    tmp_path: Path, source: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = _run(tmp_path, source, capsys)
    assert code == 0, out


@pytest.mark.parametrize(
    "marker",
    [
        "# invented-attr-ok:",
        "# invented-attr-ok: needed",
        'x = "# invented-attr-ok: a string is not a comment"',
        "# invented-attr-ok: this reason belongs to another statement\nx = 1",
    ],
)
def test_exception_needs_a_specific_reason_at_the_call(
    tmp_path: Path, marker: str, capsys: pytest.CaptureFixture[str]
) -> None:
    source: str = f'{marker}\nmonkeypatch.setattr(a, "b", c, raising=False)'
    assert _run(tmp_path, source, capsys)[0] == 1


@pytest.mark.parametrize(
    "source",
    [
        'patcher = monkeypatch.setattr\npatcher(a, "b", c, raising=False)',
        'first = monkeypatch.setattr\nsecond = first\nsecond(a, "b", c, raising=False)',
        'def f(mp):\n    mp.setattr(a, "b", c, raising=False)',
        "from functools import partial\nsoft = partial(monkeypatch.setattr, raising=False)",
        'from unittest.mock import patch as p\np("src.a.b", create=True)',
        'from unittest.mock import patch as p\np.object(a, "b", create=True)',
        "import unittest.mock as um\num.patch.multiple(a, b=1, create=True)",
    ],
)
def test_alias_or_rename_is_followed(
    tmp_path: Path, source: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = _run(tmp_path, source, capsys)
    assert code == 1, out


@pytest.mark.parametrize(
    "source",
    ["def broken(:\n", "#" * (gate.MAX_FILE_BYTES + 1), "x = 1\0\n"],
    ids=["malformed", "oversized", "null-byte"],
)
def test_unanalyzable_input_is_a_coverage_error_not_a_violation(
    tmp_path: Path, source: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = _run(tmp_path, source, capsys)
    assert code == 2
    assert "COVERAGE ERROR" in out
    assert "VIOLATION" not in out


def test_missing_scope_is_a_coverage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert gate.main(["--root", str(tmp_path), "no_such_directory"]) == 2
    assert "scope matched no Python files" in capsys.readouterr().out


def test_failure_output_and_traversal_are_bounded(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    source: str = 'monkeypatch.setattr(a, "b", c, raising=False)\n' * 500
    code, out = _run(tmp_path, source, capsys)
    assert code == 1
    assert len(out.splitlines()) == gate.MAX_REPORTED + 2
    (tmp_path / "second.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(gate, "MAX_FILES", 1)
    assert gate.main(["--root", str(tmp_path), "."]) == 2
    assert "stopped at 1 files" in capsys.readouterr().out


def test_repository_tests_invent_no_attributes() -> None:
    report: gate.Report = gate.check(gate.ROOT, gate.DEFAULT_SCOPES)
    assert report.coverage_errors == []
    assert report.violations == []
