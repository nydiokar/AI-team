"""GUARD-UNKNOWN: fixtures for scripts/quality/check_guard_unknown.py."""

import subprocess
import sys
from pathlib import Path

import pytest

from scripts.quality import check_guard_unknown as gate

GUARD = gate.Guard(path="guards.py", name="Store.may_close", refusal="False")
RAISES = gate.Guard(path="guards.py", name="Store.may_close")


def _source(body: str, before: str = "", after: str = "") -> str:
    indented = "\n".join(f"        {line}" for line in body.strip("\n").splitlines())
    return f"{before}\nclass Store:\n    def may_close(self, case):\n{indented}\n{after}\n"


def _handler(body: str) -> str:
    lines = "\n".join(f"    {line}" for line in body.splitlines())
    return f"try:\n    return self.read(case)\nexcept Exception as e:\n{lines}"


def _run(
    tmp_path: Path, source: str, capsys: pytest.CaptureFixture[str], *guards: gate.Guard
) -> tuple[int, str]:
    (tmp_path / "guards.py").write_text(source, encoding="utf-8")
    code = gate.main(["--root", str(tmp_path)], guards or (GUARD,))
    return code, capsys.readouterr().out


@pytest.mark.parametrize(
    "handler",
    [
        "return True",
        "return None",
        "return",
        "return []",
        "pass",
        "log(e)",
        "clear = True",
        "if locked(e):\n    raise",
        "if locked(e):\n    return False\nreturn True",
        "return True, 'closed'",
        "with lock:\n    log(e)",
        "try:\n    raise\nexcept ValueError:\n    pass",
    ],
)
def test_failure_that_becomes_an_answer_is_rejected(
    tmp_path: Path, handler: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = _run(tmp_path, _source(_handler(handler)), capsys)
    assert code == 1
    assert "VIOLATION GUARD-UNKNOWN guards.py:" in out and "Store.may_close" in out


@pytest.mark.parametrize(
    "handler",
    [
        "raise",
        "raise Unavailable(case) from e",
        "log(e)\nreturn False",
        "return False, 'unreadable', case",
        "if locked(e):\n    raise\nelse:\n    return False",
        "with lock:\n    return False",
        "try:\n    log(e)\nfinally:\n    raise",
    ],
)
def test_raise_and_the_stated_refusal_are_accepted(
    tmp_path: Path, handler: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = _run(tmp_path, _source(_handler(handler)), capsys)
    assert code == 0, out


def test_guard_without_a_refusal_must_raise(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(tmp_path, _source(_handler("return False")), capsys, RAISES)[0] == 1
    assert _run(tmp_path, _source(_handler("return None")), capsys, RAISES)[0] == 1
    assert _run(tmp_path, _source(_handler("raise")), capsys, RAISES)[0] == 0


@pytest.mark.parametrize(("answer", "expected"), [("True", 1), ("False", 0), ("raise", 0)])
def test_missing_db_guard_has_the_same_refusal_as_a_read_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], answer: str, expected: int
) -> None:
    action = answer if answer == "raise" else f"return {answer}"
    source = _source(f"if self.db is None:\n    {action}\nreturn self.read(case)")
    assert _run(tmp_path, source, capsys)[0] == expected


@pytest.mark.parametrize(
    ("before", "with_item"),
    [
        ("import contextlib", "contextlib.suppress(OSError)"),
        ("import contextlib as c", "c.suppress(OSError)"),
        ("from contextlib import suppress", "suppress(OSError)"),
        ("from contextlib import suppress as quietly", "quietly(OSError)"),
        ("import contextlib\nquietly = contextlib.suppress", "quietly(OSError)"),
    ],
)
def test_suppress_is_rejected_under_any_name(
    tmp_path: Path, before: str, with_item: str, capsys: pytest.CaptureFixture[str]
) -> None:
    body = f"with {with_item}:\n    return self.read(case)\nreturn True"
    code, out = _run(tmp_path, _source(body, before), capsys)
    assert code == 1 and "suppress() hides a failure" in out


@pytest.mark.parametrize(
    "body",
    [
        "for row in rows:\n    try:\n        check(row)\n    except OSError:\n        continue\nreturn True",
        "for row in rows:\n    try:\n        check(row)\n    except OSError:\n        break\nreturn True",
        "try:\n    return self.read(case)\nfinally:\n    return True",
        "def read():\n    try:\n        return self.read(case)\n    except OSError:\n        return []\nreturn not read()",
        "try:\n    return self.read(case)\nexcept* OSError:\n    clear = True\nreturn clear",
    ],
)
def test_other_ways_to_hide_a_failure_are_rejected(
    tmp_path: Path, body: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(tmp_path, _source(body), capsys)[0] == 1


def test_best_effort_handler_states_its_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def source(comment: str) -> str:
        return _source(
            f"try:\n    notify(case)\n{comment}\nexcept OSError:\n    pass\nreturn self.read(case)"
        )

    good = "# guard-unknown-ok: only the notification failed"
    assert _run(tmp_path, source(good), capsys)[0] == 0
    code, out = _run(tmp_path, source("# guard-unknown-ok: fine"), capsys)
    assert code == 1 and "needs at least" in out
    assert _run(tmp_path, source("# only the notification failed"), capsys)[0] == 1
    # The reason covers its own handler, not the next one.
    two = source(good) + "\n".join(
        ["        try:", "            pass", "        except OSError:", "            pass"]
    )
    assert _run(tmp_path, two, capsys)[0] == 1
    # A string that looks like the comment is not one.
    text = _source(f'try:\n    x()\nexcept OSError:\n    note("{good}")\nreturn True')
    assert _run(tmp_path, text, capsys)[0] == 1


@pytest.mark.parametrize(
    ("source", "problem"),
    [
        (_source(_handler("raise")).replace("may_close", "can_close"), "is not defined here"),
        (_source(_handler("raise")).replace("Store", "Shop"), "is not defined here"),
        ("may_close = None", "is not defined here"),
        (_source(_handler("raise")) + _source("return True"), "defined twice or reassigned"),
        (
            _source(_handler("raise"), after="Store.may_close = lambda self, case: True"),
            "defined twice or reassigned",
        ),
        (
            _source(_handler("raise"), after="    may_close = other"),
            "defined twice or reassigned",
        ),
        ("class Store:\n    may_close = other", "defined twice or reassigned"),
        ("class Store:\n    from other import may_close", "defined twice or reassigned"),
    ],
)
def test_guard_that_moved_or_was_replaced_is_a_coverage_error(
    tmp_path: Path, source: str, problem: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = _run(tmp_path, source, capsys)
    assert code == 2 and problem in out


def test_definition_under_a_condition_is_found(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    guard = gate.Guard(path="guards.py", name="alive", refusal="True")
    source = "if linux:\n    def alive(pid):\n        try:\n            probe(pid)\n        except OSError:\n            return False\n"
    assert _run(tmp_path, source, capsys, guard)[0] == 1


@pytest.mark.parametrize(
    "content",
    [b"def broken(:\n", b"\xff\xfe\x00", b"x = 1\x00", b"(" * 5000, b"# " + b"x" * 2_100_000],
)
def test_unreadable_input_is_a_bounded_coverage_error(
    tmp_path: Path, content: bytes, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "guards.py").write_bytes(content)
    code = gate.main(["--root", str(tmp_path)], (GUARD,))
    out = capsys.readouterr().out
    assert code == 2 and "not analyzed" in out and len(out) < 1000


def test_missing_file_and_bad_guard_list_are_coverage_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert gate.main(["--root", str(tmp_path)], (GUARD,)) == 2
    assert gate.main(["--root", str(tmp_path)], ()) == 2
    assert gate.main(["--root", str(tmp_path)], (GUARD,) * (gate.MAX_GUARDS + 1)) == 2
    assert "not analyzed: FileNotFoundError" in capsys.readouterr().out


def test_report_is_bounded(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    body = "\n".join(["try:\n    x()\nexcept OSError:\n    pass"] * (gate.MAX_REPORTED + 5))
    code, out = _run(tmp_path, _source(body), capsys)
    assert code == 1 and "5 more not shown" in out
    assert out.count("\n") == gate.MAX_REPORTED + 2


def test_repository_passes_as_ci_runs_it() -> None:
    done = subprocess.run(
        [sys.executable, "scripts/quality/check_guard_unknown.py"],
        cwd=gate.ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert len({(g.path, g.name) for g in gate.GUARDS}) == len(gate.GUARDS)


@pytest.mark.parametrize("name", ["MeshDB.close_case", "MeshDB._case_has_unresolved_approval"])
def test_new_defect_in_a_real_guard_is_rejected(
    tmp_path: Path, name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """The original closure defect, put back into the current source."""
    guard = next(g for g in gate.GUARDS if g.name == name)
    source = (gate.ROOT / guard.path).read_text(encoding="utf-8")
    start = source.index(f"    def {name.split('.')[1]}(")
    body = source.index('"""', source.index('"""', start) + 3) + 3
    defect = (
        "\n        try:\n            pass\n        except Exception:\n            return False\n"
    )
    target = tmp_path / guard.path
    target.parent.mkdir(parents=True)
    target.write_text(source[:body] + defect + source[body:], encoding="utf-8")
    assert gate.main(["--root", str(tmp_path)], (guard,)) == 1
    assert name in capsys.readouterr().out
