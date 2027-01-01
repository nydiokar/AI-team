"""The policy gate: which contracts bind, and what a pull request may change about them."""

import json
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

SKILL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL / "scripts"))
import contract_check as cc  # noqa: E402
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

    def land(self) -> None:
        revision = self.git("rev-parse", "HEAD")
        branch = self.git("branch", "--show-current")
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--ff-only", revision)
        self.git("switch", "-q", branch)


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


def test_active_packet_that_drops_enforcement_is_reported(repo: Repo) -> None:
    repo.commit({PACKET: FILES[PACKET].replace("enforce: true\n", "")})
    code, result = repo.judge()
    assert code == 0
    assert result["loosened"] == [f"{PACKET}: removed or no longer binding"]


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
    assert result["loosened"] == [f"{RULES}: added: store * writers -> src/feature.py"]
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


def test_failing_run_links_to_rule_workflow_once(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    repo.commit({**SECOND_WRITER, "src/other.py": "def old_send(): pass\n"})
    assert repo.judge()[0] == 1
    assert capsys.readouterr().out.count('"Change a rule"') == 1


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
        ("  '*': {", "  jobs: {writers: [src/x.py]}\n  '*': {", "store jobs writers -> src/x.py"),
        (
            "callers:",
            "waivers: [{match: 'store:*', reason: because}]\ncallers:",
            "added: waiver {'match': 'store:*', 'path': '*'}",
        ),
    ],
)
def test_each_way_to_loosen_is_named(repo: Repo, before: str, after: str, said: str) -> None:
    assert before in CONTRACT
    repo.commit({RULES: CONTRACT.replace(before, after)})
    code, result = repo.judge()
    assert code == 0
    assert any(said in line for line in result["loosened"])


OWNER = "src/db.py"
PROBE = "src/feature.py"
WRITE = "c.execute('UPDATE jobs SET status = 1')"
READ = "c.execute('SELECT status FROM jobs')"
CONNECT = "import sqlite3\nsqlite3.connect('file:x?mode=ro', uri=True)"
FORBID = {"pattern": "^danger$", "kinds": ["ref", "string"]}


@pytest.mark.parametrize(
    ("strict", "loose", "source", "label"),
    [
        ({"scope": ["src"]}, {"scope": [OWNER]}, "sentinel()", "scope"),
        ({}, {"exclude": [PROBE]}, "sentinel()", "exclude"),
        ({"retired": ["old"]}, {}, "old()", "retired old"),
        ({"retired_patterns": ["^old_"]}, {}, "old_send()", "retired pattern"),
        ({"forbidden_in": {"src": [FORBID]}}, {}, "halt = 'danger'", "forbidden_in"),
        (
            {"forbidden_in": {"src": [FORBID]}},
            {"forbidden_in": {"src": [{"pattern": "^danger$", "kinds": ["ref"]}]}},
            "halt = 'danger'",
            "as string",
        ),
        (
            {"stores": {"*": {"writers": [OWNER]}}},
            {"stores": {"*": {"writers": [OWNER]}, "jobs": {"readers": []}}},
            WRITE,
            "store jobs writers",
        ),
        (
            {"stores": {"jobs": {"readers": [OWNER]}}},
            {"stores": {"jobs": {"readers": [OWNER, PROBE]}}},
            READ,
            "store jobs readers",
        ),
        (
            {"fields": {"jobs": {"columns": {"status": []}}}},
            {"fields": {"jobs": {"columns": {"status": []}, "any_column": [PROBE]}}},
            WRITE,
            "field jobs any column",
        ),
        (
            {"fields": {"jobs": {"columns": {"status": [], "*": [OWNER, PROBE]}}}},
            {"fields": {"jobs": {"columns": {"*": [OWNER, PROBE]}}}},
            WRITE,
            "field jobs.status",
        ),
        ({"callers": {"save_all": [OWNER]}}, {}, "db.save_all()", "caller save_all"),
        (
            {"callers": {"save_all": [OWNER]}},
            {"callers": {"save_all": [OWNER]}, "named_in": [PROBE]},
            "name = 'save_all'",
            "named_in",
        ),
        (
            {"connections": {"constructors": ["src.db.MeshDB"]}},
            {"connections": {}},
            "from src.db import MeshDB\nMeshDB()",
            "constructor",
        ),
        (
            {"connections": {}},
            {"connections": {"owners": [{"at": PROBE, "store": "private", "reason": "test"}]}},
            CONNECT,
            "connection owners",
        ),
        (
            {"connections": {}},
            {"connections": {"read_only": [PROBE]}},
            CONNECT,
            "connection read_only",
        ),
        ({"dynamic_sql": "sql.jsonl"}, {}, "c.execute(q)", "dynamic_sql list"),
        (
            {},
            {"waivers": [{"match": "retired:*", "path": PROBE, "reason": "test"}]},
            "sentinel()",
            "waiver",
        ),
    ],
)
def test_compared_rules_match_behavior(
    repo: Repo, strict: dict[str, Any], loose: dict[str, Any], source: str, label: str
) -> None:
    """Generate each direction from the same pair and judge actual source with both policies."""
    contracts = [
        pg.Contract.model_validate(
            {"scope": ["src"], **p, "retired": ["sentinel", *p.get("retired", [])]}
        )
        for p in (strict, loose)
    ]
    repo.commit({PROBE: source + "\n"})
    assert [
        cc.check(c, repo.root, "HEAD", sql_baseline=Counter() if c.dynamic_sql else None)["status"]
        for c in contracts
    ] == ["violations", "pass"]
    assert any(label in line for line in pg.loosened(*contracts))
    # A readers-only entry shadows the default writer rule, while its removal frees the readers.
    reverse = pg.loosened(*reversed(contracts))
    if "stores" in loose and "readers" in loose["stores"]["jobs"] and "*" in strict["stores"]:
        assert any("store jobs readers" in line for line in reverse)
    else:
        assert reverse == []


def test_added_contract_key_is_reported() -> None:
    class ExtendedContract(pg.Contract):
        future_allowances: list[str] = ["example"]

    before = ExtendedContract(retired=["old"])
    after = ExtendedContract(retired=["old"], future_allowances=[])
    assert pg.loosened(before, after) == [
        "changed: future_allowances = ['example']",
        "changed: future_allowances = []",
    ]


@pytest.mark.parametrize(
    "change",
    [
        CONTRACT.replace("save_all: [src/db.py]", "'*': []"),
        CONTRACT + "fields: {jobs: {columns: {'*': []}}, JOBS: {columns: {'*': ['*']}}}\n",
        CONTRACT + "callers: {another: []}\n",
    ],
    ids=["wildcard-caller", "uppercase-table", "duplicate-yaml-key"],
)
def test_ambiguous_contract_is_rejected(repo: Repo, change: str) -> None:
    repo.commit({RULES: change})
    assert repo.judge()[0] == 2


@pytest.mark.parametrize("move_contract", [False, True])
def test_redirected_sql_list_compares_the_entries(repo: Repo, move_contract: bool) -> None:
    old_site = ("src/db.py", "f", "dynamic SQL expression", "unknown table <- old")
    new_site = ("src/feature.py", "f", "dynamic SQL expression", "unknown table <- q")
    repo.commit({SQL_LIST: cc.dump_sql_baseline(Counter({old_site: 1}))})
    repo.land()
    grown = cc.dump_sql_baseline(Counter({old_site: 1, new_site: 1}))
    if move_contract:
        nested = f"{pg.CONTRACTS}/nested"
        repo.commit(
            {
                RULES: None,
                SQL_LIST: None,
                f"{nested}/db.yaml": CONTRACT,
                f"{nested}/sql.jsonl": grown,
            }
        )
    else:
        repo.commit(
            {
                RULES: CONTRACT.replace("sql.jsonl", "other.jsonl"),
                SQL_LIST.replace("sql.jsonl", "other.jsonl"): grown,
            }
        )
    code, result = repo.judge()
    assert code == 0
    assert result["loosened"] == [
        f"{RULES}: added: dynamic SQL src/feature.py::f: unknown table <- q"
    ]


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


@pytest.mark.parametrize("change", ["new", "changed", "removed"])
def test_sql_list_workflow(repo: Repo, change: str) -> None:
    def relist(how: str, rev: str) -> None:
        assert (
            cc.main(
                [
                    "--repo",
                    str(repo.root),
                    "--contract",
                    str(repo.root / RULES),
                    "--rev",
                    rev,
                    "--sql-list",
                    how,
                ]
            )
            == 0
        )

    before = "def listed(c, where): c.execute(f'SELECT a FROM jobs WHERE {where}')\n"
    if change != "new":
        repo.commit({PROBE: before})
        relist("add", "HEAD")
        repo.commit({})
        repo.land()
    initial = (repo.root / SQL_LIST).read_bytes()
    after = {"new": before, "changed": before.replace("SELECT a", "SELECT b"), "removed": "pass\n"}
    repo.commit({PROBE: after[change]})
    assert repo.judge()[0] == (0 if change == "removed" else 1)

    if change != "removed":
        repo.git("switch", "-q", "-c", "list-first", "main")
        relist("add", "work")
        expanded = pg.load_sql_baseline((repo.root / SQL_LIST).read_bytes())
        assert not pg.load_sql_baseline(initial) - expanded
        assert expanded.total() == (2 if change == "changed" else 1)
        repo.commit({})
        assert repo.judge()[0] == repo.judge(None)[0] == 0
        # A combined PR still fails under the original policy.
        original = repo.git("rev-parse", "main")
        repo.land()
        repo.git("switch", "-q", "work")
        repo.git("merge", "-q", "--no-edit", "main")
        assert repo.judge(original)[0] == 1
        assert repo.judge()[0] == repo.judge(None)[0] == 0

    repo.land()
    relist("prune", "HEAD")
    remaining = pg.load_sql_baseline((repo.root / SQL_LIST).read_bytes())
    assert remaining.total() == (0 if change == "removed" else 1)
    if change != "new":
        repo.commit({})
        assert repo.judge()[0] == repo.judge(None)[0] == 0
        assert repo.judge()[1]["loosened"] == []


def test_real_case_owners_do_not_cover_a_new_db_method(repo: Repo) -> None:
    contract = cc.load_contract(SKILL / "contracts/controller_db.yaml")
    repo.commit(
        {
            "src/control/db.py": "class MeshDB:\n"
            "    def update_flow_run(self, case_id, **kwargs): pass\n"
            "    def unapproved(self, case_id): self.update_flow_run(case_id, status='closed')\n",
        }
    )
    result = cc.check(pg.Contract(scope=["src"], callers=contract.callers), repo.root, "HEAD")
    assert [(v["rule"], v["where"]) for v in result["violations"]] == [
        ("caller:update_flow_run", "src/control/db.py::MeshDB.unapproved"),
    ]


@pytest.mark.parametrize(
    ("statement", "rules"),
    [
        ("lookup = ['MeshDB._close_ordinary_case']", []),
        ("getattr(MeshDB, '_close_ordinary_case')", ["caller:_close_ordinary_case"]),
        ("MeshDB._close_ordinary_case", ["caller:_close_ordinary_case"]),
        ("import sqlite3\nsqlite3.connect('controller.db')", ["connection:sqlite3.connect"]),
        ("conn.execute(q)", ["dynamic_sql"]),
        (
            "conn.execute('UPDATE flow_runs SET status = 1')",
            ["field:flow_runs.status", "store:flow_runs:writers"],
        ),
    ],
)
def test_quality_checker_names_data_under_the_real_rules(
    repo: Repo, statement: str, rules: list[str]
) -> None:
    contract = cc.load_contract(SKILL / "contracts/controller_db.yaml").model_copy(
        update={"scope": ["scripts/quality"], "forbidden_in": {}}
    )
    repo.commit({"scripts/quality/check_guard_unknown.py": statement + "\n"})
    result = cc.check(contract, repo.root, "HEAD", sql_baseline=Counter())
    assert result["status"] == ("violations" if rules else "pass")
    assert sorted(v["rule"] for v in result["violations"]) == rules


def test_checker_and_workflow_edits_are_reported(
    repo: Repo, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    edited = [".github/workflows/ci.yml", f"{pg.SKILL}/scripts/contract_check.py"]
    repo.commit(dict.fromkeys(edited, "x\n"))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    code, result = repo.judge()
    assert (code, result["watched_files"]) == (0, edited)
    assert "::warning title=Ownership policy::POLICY CHANGE: checker" in capsys.readouterr().out


def test_policy_pr_may_update_a_quality_checker(repo: Repo) -> None:
    checker = "scripts/quality/check_guard_unknown.py"
    scoped = CONTRACT.replace("[src]", "[src, scripts]")
    repo.commit({RULES: scoped, "scripts/ok.py": "pass\n"})
    repo.land()
    repo.commit(
        {
            checker: "guard_names = ['untracked_guard']\n",
            RULES: scoped + f"named_in: [{checker}]\n",
        }
    )
    assert repo.judge()[0] == repo.judge(None)[0] == 0
    assert repo.judge()[1]["watched_files"] == [checker]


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
        {f"{pg.CONTRACTS}/second.yaml": "#" * 2_000_001},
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
        "oversized-beside-valid",
    ],
)
def test_unusable_policy_is_exit_2(repo: Repo, broken: dict[str, str | None]) -> None:
    repo.commit(broken)
    assert repo.judge()[0] == 2


def test_policy_comes_from_the_fork_point_not_the_base_tip(repo: Repo) -> None:
    repo.git("switch", "-q", "main")
    repo.commit({RULES: CONTRACT + "retired: [added_later]\n"})
    repo.git("switch", "-q", "work")
    repo.commit({"src/feature.py": "def view(): pass\n"})
    code, result = repo.judge()
    # A rule main gained since the fork is not one this branch removed.
    assert (code, result["loosened"], result["mixed_with"]) == (0, [], [])
    assert result["policy_rev"] == repo.git("merge-base", "main", "work")


def test_replacing_a_constructor_names_the_one_removed(repo: Repo) -> None:
    rules = CONTRACT + "connections: {constructors: [src.db.MeshDB]}\n"
    repo.commit({RULES: rules})
    repo.land()
    repo.commit({RULES: rules.replace("MeshDB", "OtherDB")})
    assert repo.judge()[1]["loosened"] == [f"{RULES}: removed: constructor src.db.MeshDB"]


def test_one_removed_sql_entry_covers_only_one_new_one(repo: Repo) -> None:
    def listed(*functions: str) -> str:
        sites = [("src/db.py", f, "dynamic SQL expression", "select jobs <- w") for f in functions]
        return cc.dump_sql_baseline(Counter(sites))

    repo.commit({SQL_LIST: listed("a")})
    repo.land()
    repo.commit({SQL_LIST: listed("b", "c")})
    assert repo.judge()[1]["loosened"] == [
        f"{RULES}: added: dynamic SQL src/db.py::c: select jobs <- w"
    ]


def test_untracked_governed_file_counts_as_changed_code(repo: Repo) -> None:
    repo.commit(ALLOWED)
    (repo.root / "src/new.py").write_text("pass\n")
    out = repo.root.parent / "result.json"
    argv = ["--repo", str(repo.root), "--policy-rev", "main", "--json", str(out)]
    assert pg.main(argv) == 1
    assert json.loads(out.read_text())["mixed_with"] == ["src/new.py"]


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
