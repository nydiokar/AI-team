"""The policy gate: which contracts bind, and what a pull request may change about them."""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

SKILL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL / "scripts"))
import policy_gate as pg  # noqa: E402

RULES = f"{pg.CONTRACTS}/db.yaml"
SQL_LIST = f"{pg.CONTRACTS}/sql.jsonl"
PACKET = f"{pg.PACKETS}/AGENT_1_CUTOVER.md"
CONTRACT = """scope: [src]
stores:
  '*': {writers: [src/db.py]}
callers:
  save_all: [src/db.py]
dynamic_sql: sql.jsonl
"""
FILES: dict[str, str] = {
    RULES: CONTRACT,
    SQL_LIST: "",
    PACKET: "```yaml\nstatus: active\n```\n\n```arch-contract\nenforce: true\nscope: [src]\nretired: [old_send]\n```\n",
    f"{pg.PACKETS}/AGENT_2_PLANNED.md": "```yaml\nstatus: active\n```\n\n```arch-contract\nscope: [src]\nretired: [save]\n```\n",
    "src/db.py": "def save(c): c.execute('INSERT INTO jobs (a) VALUES (1)')\n",
    "src/feature.py": "def view(c): return c.execute('SELECT * FROM jobs')\n",
    "README.md": "x\n",
}
SECOND_WRITER = {"src/feature.py": "def add(c): c.execute('INSERT INTO jobs (a) VALUES (2)')\n"}
ALLOWED = {RULES: CONTRACT.replace("[src/db.py]}", "[src/db.py, src/feature.py]}")}


class Repo:
    def __init__(self, root: Path) -> None:
        self.root: Path = root
        root.mkdir()
        self.git("init", "-q", "-b", "main")
        self.commit(FILES)
        self.git("switch", "-q", "-c", "work")

    def git(self, *args: str) -> str:
        identity: list[str] = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        return subprocess.run(
            ["git", "-C", str(self.root), *identity, *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self, files: dict[str, str | None]) -> None:
        for name, content in files.items():
            path: Path = self.root / name
            if content is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "change")

    def judge(self, policy_rev: str | None = "main") -> tuple[int, dict[str, Any]]:
        out: Path = self.root.parent / "result.json"
        out.unlink(missing_ok=True)
        base: list[str] = ["--policy-rev", policy_rev] if policy_rev else []
        code: int = pg.main(["--repo", str(self.root), "--rev", "HEAD", *base, "--json", str(out)])
        return code, json.loads(out.read_text()) if out.exists() else {}


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    return Repo(tmp_path / "repo")


def test_unrelated_change_passes_and_planned_packets_do_not_bind(repo: Repo) -> None:
    repo.commit({"README.md": "y\n"})
    code, result = repo.judge()
    assert (code, result["loosened"]) == (0, [])
    assert set(result["contracts"]) == {RULES, PACKET}


def test_done_packet_binds_without_the_flag(repo: Repo) -> None:
    done = FILES[PACKET].replace("enforce: true\n", "").replace("status: active", "status: done")
    repo.commit({PACKET: done, "src/feature.py": "def old_send(): pass\n"})
    assert repo.judge(None)[0] == 1


@pytest.mark.parametrize(
    "code",
    [
        SECOND_WRITER,
        {"src/feature.py": "def old_send(): pass\n"},
        {"src/feature.py": "def f(db): db.save_all()\n"},
        {"src/feature.py": "def f(c, q): c.execute(q)\n"},
    ],
    ids=["second-writer", "retired-name", "caller", "dynamic-sql"],
)
@pytest.mark.parametrize(
    "cover",
    [
        {},
        {
            RULES: None,
            SQL_LIST: None,
            PACKET: None,
            f"{pg.CONTRACTS}/other.yaml": "scope: [src]\nretired: [zzz]\n",
        },
        {
            RULES: CONTRACT.replace("scope: [src]", "scope: [src]\nexclude: [src/feature.py]"),
            PACKET: FILES[PACKET].replace("enforce: true\n", ""),
        },
        {
            RULES: CONTRACT.replace("[src/db.py]", "['src/*']"),
            SQL_LIST: '{"file": "src/feature.py", "function": "f", "detail": "dynamic SQL expression", "sql": "unknown table <- q"}\n',
            PACKET: FILES[PACKET].replace("old_send", "something_else"),
        },
    ],
    ids=["open", "rules-deleted", "file-excluded", "rules-loosened"],
)
def test_base_contracts_judge_the_change(
    repo: Repo, code: dict[str, str], cover: dict[str, str | None]
) -> None:
    repo.commit({**code, **cover})
    assert repo.judge()[0] == 1
    if cover:
        assert repo.judge(None)[0] == 0  # its own contracts would have let it through


def test_legitimate_contract_change_goes_first_and_alone(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    repo.commit(ALLOWED)
    code, result = repo.judge()
    assert code == 0
    assert result["loosened"] == [f"{RULES}: added: store writers * -> src/feature.py"]
    assert "POLICY CHANGE: these rules get looser" in capsys.readouterr().out

    repo.git("switch", "-q", "main")
    repo.git("merge", "-q", "--ff-only", "work")
    repo.git("switch", "-q", "work")
    repo.commit(SECOND_WRITER)
    code, result = repo.judge()
    assert (code, result["loosened"]) == (0, [])


def test_loosening_beside_governed_code_fails_even_when_the_code_is_fine(repo: Repo) -> None:
    repo.commit({**ALLOWED, "src/feature.py": "def view(): pass\n"})
    code, result = repo.judge()
    assert (code, result["mixed_with"]) == (1, ["src/feature.py"])


def test_tighter_contract_may_come_with_code(repo: Repo) -> None:
    tighter = CONTRACT + "retired: [legacy_view]\nfields:\n  jobs: {columns: {a: [src/db.py]}}\n"
    tighter = tighter.replace("  '*'", "  users: {writers: []}\n  '*'")
    repo.commit({RULES: tighter, "src/feature.py": "def view(): pass\n"})
    code, result = repo.judge()
    assert (code, result["loosened"]) == (0, [])


@pytest.mark.parametrize(
    ("before", "after", "said"),
    [
        ("scope: [src]", "scope: [src/db.py]", "removed: scope src"),
        ("callers:\n  save_all: [src/db.py]\n", "", "removed: caller save_all"),
        ("dynamic_sql: sql.jsonl\n", "", "removed: dynamic_sql list"),
        ("  '*': {", "  jobs: {writers: [src/x.py]}\n  '*': {", "store writers jobs -> src/x.py"),
        (
            "callers:",
            "waivers: [{match: 'store:*', reason: because}]\ncallers:",
            "added: waiver store:* in *",
        ),
    ],
)
def test_each_way_to_loosen_is_named(repo: Repo, before: str, after: str, said: str) -> None:
    assert before in CONTRACT
    repo.commit({RULES: CONTRACT.replace(before, after)})
    code, result = repo.judge()
    assert code == 0
    assert any(said in line for line in result["loosened"])


def test_moved_sql_entry_is_not_a_new_allowance(repo: Repo) -> None:
    def entry(function: str, sql: str) -> str:
        fields = {"file": "src/db.py", "function": function, "detail": "d", "sql": sql}
        return json.dumps(fields) + "\n"

    base = pg.load_sql_baseline(
        (entry("a", "select t <- w") + entry("a", "unknown table <- q")).encode()
    )
    moved = pg.load_sql_baseline(
        (entry("b", "select t <- w") + entry("b", "unknown table <- q")).encode()
    )
    assert pg._new_entries(base, moved) == ["added: dynamic SQL src/db.py::b: unknown table <- q"]


def test_checker_and_workflow_edits_are_reported(
    repo: Repo, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    edited = [".github/workflows/ci.yml", f"{pg.SKILL}/scripts/contract_check.py"]
    repo.commit(dict.fromkeys(edited, "x\n"))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    code, result = repo.judge()
    assert (code, result["watched_files"]) == (0, edited)
    assert "::warning title=Ownership policy::POLICY CHANGE: checker" in capsys.readouterr().out


@pytest.mark.parametrize(
    "broken",
    [
        {RULES: None, SQL_LIST: None},
        {SQL_LIST: None},
        {SQL_LIST: "{}\n"},
        {RULES: "scope: [src"},
        {RULES: "- a\n- b\n"},
        {RULES: CONTRACT + "surprise: 1\n"},
        {RULES: "#" * 2_000_001},
        {f"{pg.CONTRACTS}/notes.txt": "x"},
        {PACKET: FILES[PACKET] + FILES[PACKET]},
    ],
    ids=[
        "none",
        "no-list",
        "bad-list",
        "yaml",
        "shape",
        "key",
        "oversized",
        "format",
        "two-blocks",
    ],
)
def test_unusable_policy_is_exit_2(repo: Repo, broken: dict[str, str | None]) -> None:
    repo.commit(broken)
    assert repo.judge()[0] == 2


def test_unusable_source_and_revision_are_exit_2(repo: Repo) -> None:
    assert repo.judge("no-such-revision")[0] == 2
    repo.commit({"src/broken.py": "def (\n", **SECOND_WRITER})
    code, result = repo.judge()
    assert (code, result["status"]) == (2, "incomplete")
    # The violation beside it is still shown.
    assert result["contracts"][RULES]["violations"]


def test_report_is_bounded(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    owners = ", ".join(f"src/generated_{n}.py" for n in range(3000))
    repo.commit({RULES: CONTRACT.replace("[src/db.py]}", f"[src/db.py, {owners}]}}")})
    assert repo.judge()[0] == 0
    printed = capsys.readouterr().out
    assert "... +2960 more" in printed
    assert len(printed) < 10_000


def test_contracts_of_this_repository_load() -> None:
    policy = pg.load_policy(SKILL.parents[2], None)
    jobs = {path.split("_")[1] for path in policy.contracts if path.startswith(pg.PACKETS)}
    assert {"102", "111", "117", "121", "127"} <= jobs
    assert all(policy.sql_list(path) is None or policy.sql_list(path) for path in policy.contracts)
