"""Exercise the Ruff debt gate with real diagnostics and temporary Git history."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.quality import check_ruff_debt

CHECKER = Path(check_ruff_debt.__file__).resolve()
LEGACY = "def job():\n    try:\n        submit()\n    except Exception:  # noqa: BLE001, S110\n        pass\n"


def test_ruff_debt_gate_ratchets_against_trusted_git_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-c", "user.name=Quality Test", "-c", "user.email=quality@example.test", *args],
            text=True,
            timeout=30,
        ).strip()

    def gate(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(CHECKER), *args],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def save_current_findings() -> None:
        findings = check_ruff_debt.scan()
        check_ruff_debt.BASELINE.write_text(
            "".join(json.dumps(key) + "\n" for key in sorted(findings) for _ in findings[key])
        )

    git("init", "-q")
    candidate = tmp_path / "candidate.py"
    candidate.write_text(LEGACY)
    git("add", "candidate.py")
    git("commit", "-qm", "before baseline")
    base = git("rev-parse", "HEAD")
    check_ruff_debt.BASELINE.parent.mkdir(parents=True)
    save_current_findings()
    git("add", str(check_ruff_debt.BASELINE))
    git("commit", "-qm", "initial baseline")
    bootstrap = git("rev-parse", "HEAD")
    ci_args = ("--base", base, "--bootstrap", bootstrap)

    clean = gate(*ci_args)
    assert clean.returncode == 0, clean.stderr
    assert "0 new, 0 resolved, 2 inherited" in clean.stdout

    candidate.write_text("\n\n" + LEGACY)
    assert gate(*ci_args).returncode == 0
    candidate.write_text(LEGACY.replace("def job", "def moved_job"))
    relocated = gate(*ci_args)
    assert relocated.returncode == 1
    assert "2 new, 2 resolved, 0 inherited" in relocated.stdout

    candidate.write_text(LEGACY + LEGACY.split("\n", 1)[1])
    (tmp_path / ".gitignore").write_text("candidate.py\n")
    (tmp_path / "ruff.toml").write_text('exclude = ["candidate.py"]\n')
    duplicate = gate(*ci_args)
    assert duplicate.returncode == 1
    assert "candidate.py:8:12: BLE001" in duplicate.stdout
    assert "2 new, 0 resolved, 2 inherited" in duplicate.stdout

    # A rewritten ledger can match the new source but may not exceed trusted counts.
    save_current_findings()
    expanded = gate(*ci_args)
    assert expanded.returncode == 1
    assert "2 unauthorized baseline additions" in expanded.stdout

    candidate.write_text("def job():\n    submit()\n")
    assert gate(*ci_args).returncode == 1
    assert gate("--reduce").returncode == 0
    reduced = gate(*ci_args)
    assert reduced.returncode == 0
    assert "0 new, 2 resolved, 0 inherited" in reduced.stdout

    git("add", "candidate.py", str(check_ruff_debt.BASELINE))
    git("commit", "-qm", "retire repaired findings")
    new_base = git("rev-parse", "HEAD")
    candidate.write_text(LEGACY)
    save_current_findings()
    restored = gate("--base", new_base, "--bootstrap", bootstrap)
    assert restored.returncode == 1
    assert "2 unauthorized baseline additions" in restored.stdout
