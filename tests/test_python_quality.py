"""Probe the blocking checks with temporary files and no network or agents."""

import ast
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def missing_urlopen_timeout(source: str) -> list[int]:
    """Find direct urllib.request.urlopen calls without an explicit socket timeout."""
    nodes = list(ast.walk(ast.parse(source)))
    names: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "urllib.request":
                    names.add(f"{alias.asname or 'urllib.request'}.urlopen")
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            for alias in node.names:
                if (node.module, alias.name) == ("urllib.request", "urlopen"):
                    names.add(alias.asname or alias.name)
                elif (node.module, alias.name) == ("urllib", "request"):
                    names.add(f"{alias.asname or alias.name}.urlopen")

    violations: list[int] = []
    for node in nodes:
        if not isinstance(node, ast.Call) or ast.unparse(node.func) not in names:
            continue
        timeout = next(
            (kw.value for kw in node.keywords if kw.arg == "timeout"),
            node.args[2]
            if len(node.args) > 2 and not any(isinstance(arg, ast.Starred) for arg in node.args[:3])
            else None,
        )
        if timeout is None or (
            isinstance(timeout, ast.Constant)
            and (not isinstance(timeout.value, (float, int)) or timeout.value <= 0)
        ):
            violations.append(node.lineno)
    return violations


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("import urllib.request\nurllib.request.urlopen(url)", [2]),
        ("from urllib.request import urlopen as read\nread(url, timeout=None)", [2]),
        ("from urllib import request as req\nreq.urlopen(url, None, 0)", [2]),
        ("import urllib.request as req\nreq.urlopen(url, None, 2)", []),
        ("from urllib.request import urlopen\nurlopen(url, timeout=budget)", []),
        ("from other_module import urlopen\nurlopen(url)", []),
    ],
)
def test_urlopen_timeout_detection(source: str, expected: list[int]) -> None:
    assert missing_urlopen_timeout(source) == expected


def test_production_urlopen_calls_have_explicit_timeouts() -> None:
    violations = [
        f"{path.relative_to(ROOT)}:{line}"
        for path in sorted((ROOT / "src").rglob("*.py"))
        for line in missing_urlopen_timeout(path.read_text(encoding="utf-8-sig"))
    ]
    assert not violations, "Pass an explicit socket timeout to urlopen:\n" + "\n".join(violations)


def test_ruff_rejects_and_remediates_quality_violations(tmp_path: Path) -> None:
    candidate = tmp_path / "candidate.py"
    candidate.write_text("from typing import Optional\n\nx:Optional[int]=None\n")

    def ruff(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "ruff", *args, str(candidate)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    lint = ruff("check")
    assert lint.returncode == 1 and "UP045" in lint.stdout
    assert ruff("format", "--check").returncode == 1

    assert ruff("check", "--fix", "--no-unsafe-fixes").returncode == 0
    assert ruff("format").returncode == 0
    assert candidate.read_text() == "x: int | None = None\n"
    assert ruff("check").returncode == 0
    assert ruff("format", "--check").returncode == 0


def test_type_gate_rejects_new_error(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "config").mkdir()
    (tmp_path / "src" / "injected.py").write_text('value: int = "wrong"\n')
    (tmp_path / "config" / "__init__.py").touch()
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/quality/check_types.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 1
    assert "src/injected.py" in result.stderr and "[assignment]" in result.stderr


def test_runtime_deprecation_fails_pytest(tmp_path: Path) -> None:
    candidate = tmp_path / "test_deprecation.py"
    candidate.write_text(
        "import warnings\n\ndef test_deprecated_call():\n"
        "    warnings.warn('quality gate warning', DeprecationWarning)\n"
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            str(ROOT / "pyproject.toml"),
            "--tb=short",
            str(candidate),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 1
    assert "DeprecationWarning: quality gate warning" in result.stdout
