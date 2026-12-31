"""Owner rules of the contract checker: connections, tables, columns, callers, dynamic SQL."""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import contract_check as cc  # noqa: E402

CONNECT: dict[str, Any] = {
    "scope": ["src"],
    "connections": {
        "constructors": ["src.db.Store"],
        "read_only": ["src/tools/*"],
        "owners": [
            {"at": "src/db.py::Store._conn", "store": "controller", "reason": "factory"},
            {"at": "src/cache.py::Cache.open", "store": "private", "reason": "its own file"},
        ],
    },
}
FIELDS: dict[str, Any] = {
    "scope": ["src"],
    "fields": {
        "jobs": {
            "any_column": ["src/db.py::Store.save"],
            "columns": {"status": ["src/db.py::Store.finish"], "note": ["src/db.py"], "*": []},
        }
    },
}
CALLERS: dict[str, Any] = {"scope": ["src"], "callers": {"save_all": ["src/db.py", "src/tools/*"]}}


def write(root: Path, files: dict[str, str | bytes]) -> None:
    for name, content in files.items():
        path: Path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    return tmp_path


def run(repo: Path, contract: dict[str, Any], files: dict[str, str | bytes]) -> dict[str, Any]:
    write(repo, files)
    return cc.check(cc.Contract.model_validate(contract), repo, None)


def found(result: dict[str, Any]) -> list[tuple[str, str, int]]:
    return [(v["rule"], v["file"], v["line"]) for v in result["violations"]]


# --- DB-CONNECT-OWNER -------------------------------------------------------------------------
@pytest.mark.parametrize(
    "source",
    [
        "import sqlite3\ndef f(p): return sqlite3.connect(p)",
        "import sqlite3 as lite\ndef f(p): return lite.connect(p)",
        "from sqlite3 import dbapi2 as d\ndef f(p): return d.connect(p)",
        "from sqlite3 import connect as go\ndef f(p): return go(p)",
        "import sqlite3\nlite = sqlite3\ndef f(p): return lite.connect(p)",
        "import sqlite3\nopener = sqlite3.connect",
        "import sqlite3\ndef f(p): return getattr(sqlite3, 'connect')(p)",
        "import sqlite3\ndef f(p): return sqlite3.Connection(p)",
        "import sqlite3\nclass Mine(sqlite3.Connection): pass",
        "import functools, sqlite3\nopener = functools.partial(sqlite3.connect, 'x')",
        "import importlib\ndef f(p): return importlib.import_module('sqlite3').connect(p)",
        "from src.other import sqlite3 as hidden\ndef f(p): return hidden.connect(p)",
        "from src.db import Store\ndef f(p): return Store(p)",
        "from src.reexport import Store as S\ndef f(p): return S(p)",
        "import sqlite3\ndef f(p): return sqlite3.connect(f'file:{p}?mode=ro', uri=True)",
        "def f(conn, p): conn.execute('ATTACH DATABASE ? AS other', (p,))",
        "import sys\ndef f(p): return sys.modules['sqlite3'].connect(p)",
    ],
)
def test_undeclared_connection_is_rejected(repo: Path, source: str) -> None:
    result = run(repo, CONNECT, {"src/feature.py": source})
    assert result["status"] == "violations"
    assert {rule.split(":")[0] for rule, *_ in found(result)} == {"connection"}
    assert len(result["violations"]) == 1


@pytest.mark.parametrize(
    ("path", "source"),
    [
        (
            "src/db.py",
            "import sqlite3\nclass Store:\n  def _conn(self): return sqlite3.connect('x')",
        ),
        (
            "src/cache.py",
            "import sqlite3\nclass Cache:\n  def open(self): return sqlite3.connect('c')",
        ),
        (
            "src/tools/report.py",
            "import sqlite3\ndef f(p): return sqlite3.connect(f'file:{p}?mode=ro', uri=True)",
        ),
        (
            "src/tools/pick.py",
            "import sqlite3\ndef f(p): return sqlite3.connect("
            "f'file:{p or 1}?mode=ro' if p else 'file:x?mode=ro', uri=True)",
        ),
        (
            "src/types.py",
            "import sqlite3\nfrom src.db import Store\n"
            "def f(c: sqlite3.Connection, s: Store | None = None) -> list[sqlite3.Connection]:\n"
            "  assert isinstance(c, sqlite3.Connection)\n  own: Store = s\n  return [c]",
        ),
        ("src/errors.py", "import sqlite3\ndef f():\n  try: pass\n  except sqlite3.Error: raise"),
        ("src/net.py", "async def f(client): await client.connect()"),
    ],
)
def test_legitimate_connection_use_is_accepted(repo: Path, path: str, source: str) -> None:
    result = run(repo, CONNECT, {path: source})
    assert (result["status"], result["violations"]) == ("pass", [])


def test_owner_covers_one_function_not_its_file(repo: Path) -> None:
    source = "import sqlite3\nclass Store:\n  def other(self): return sqlite3.connect('x')"
    assert found(run(repo, CONNECT, {"src/db.py": source})) == [
        ("connection:sqlite3.connect", "src/db.py", 3)
    ]


@pytest.mark.parametrize(
    "target",
    [
        "p",
        "f'file:{p}?mode=ro&mode=rw'",
        "f'file:{p}?mode=ro' if p else f'file:{p}?mode=rwc'",
        "f'file:{p}?mode=ro' if p else p",
        "p or 'file:x?mode=ro'",
        "p + ('?mode=ro' if p else '')",
    ],
    ids=[
        "unseen",
        "both-modes",
        "writable-branch",
        "unseen-branch",
        "unseen-first-choice",
        "nested",
    ],
)
def test_read_only_must_be_visible_in_the_source(repo: Path, target: str) -> None:
    source = f"import sqlite3\ndef f(p): return sqlite3.connect({target}, uri=True)"
    assert run(repo, CONNECT, {"src/tools/a.py": source})["status"] == "violations"


@pytest.mark.parametrize(
    "source",
    [
        "import sqlite3\ndef f(name): return getattr(sqlite3, name)('x')",
        "from sqlite3 import *",
        "import sqlite3\nclass A:\n  db = sqlite3\n  def f(self): return self.db.connect('x')",
        "import sqlite3\ndef f(db=sqlite3): return db.connect('x')",
    ],
)
def test_driver_that_cannot_be_followed_is_a_coverage_error(repo: Path, source: str) -> None:
    result = run(repo, CONNECT, {"src/feature.py": source})
    assert result["status"] == "incomplete"
    assert "unresolved database driver use: src/feature.py" in result["analysis_errors"][0]


# --- DB-SQL-OWNER -----------------------------------------------------------------------------
def test_table_without_its_own_entry_falls_under_the_star_rule(repo: Path) -> None:
    contract = {
        "scope": ["src"],
        "stores": {"*": {"writers": ["src/db.py"]}, "mine": {"writers": ["src/a.py"]}},
    }
    files = {
        "src/a.py": "def f(c):\n  c.execute('DELETE FROM mine')\n  c.execute('DELETE FROM jobs')",
        "src/db.py": "def f(c): c.execute('INSERT INTO brand_new (a) VALUES (1)')",
        "src/reader.py": "def f(c): c.execute('SELECT * FROM jobs')",
    }
    assert found(run(repo, contract, files)) == [("store:jobs:writers", "src/a.py", 3)]


def test_sql_passed_to_a_helper_is_checked_at_the_caller(repo: Path) -> None:
    source = (
        "class Private:\n"
        "  def _run(self, sql, args=()): return self.conn.execute(sql, args)\n"
        "  def fine(self): self._run('DELETE FROM own')\n"
        "  def leak(self): self._run(sql='DELETE FROM jobs')\n"
    )
    contract = {"scope": ["src"], "stores": {"jobs": {"writers": ["src/db.py"]}}}
    assert found(run(repo, contract, {"src/p.py": source})) == [
        ("store:jobs:writers", "src/p.py", 4)
    ]


# --- DB-FIELD-OWNER ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("statement", "columns"),
    [
        ("\"UPDATE jobs SET status = 'x' WHERE id = 1\"", ["status"]),
        ('"UPDATE main.jobs SET note = 1, \\"status\\" = 2"', ["status"]),
        ('"UPDATE jobs AS j SET (note, status) = (SELECT 1, 2)"', ["status"]),
        ('"INSERT INTO jobs (id, status) VALUES (1, 2)"', ["id", "status"]),
        (
            '"INSERT INTO jobs (note) VALUES (1) ON CONFLICT(id) DO UPDATE SET status = 3"',
            ["status"],
        ),
        ('"INSERT OR REPLACE INTO jobs (note) VALUES (1)"', ["*"]),
        ('"REPLACE INTO jobs VALUES (1)"', ["*"]),
        ('"DELETE FROM jobs"', ["*"]),
        ('f"UPDATE jobs SET {sets} WHERE id = 1"', ["*"]),
        ('f"UPDATE jobs SET {name} = ? WHERE id = 1"', ["*"]),
        ('f"UPDATE jobs SET note = {value}"', ["*"]),
        ('f"INSERT INTO jobs ({names}) VALUES (1)"', ["*"]),
        # The unread tail could be an upsert that writes any column.
        ('f"INSERT INTO jobs (note) VALUES (1) {value}"', ["*"]),
        # A missing ';' does not turn a delete into a narrower write.
        ('"DELETE FROM jobs UPDATE SET note = 1"', ["*"]),
    ],
)
def test_undeclared_column_writer_is_rejected(
    repo: Path, statement: str, columns: list[str]
) -> None:
    source = f"class Store:\n  def later(self, c, sets, name, names, value): c.execute({statement})"
    result = run(repo, FIELDS, {"src/db.py": source})
    assert found(result) == [(f"field:jobs.{c}", "src/db.py", 2) for c in columns]


@pytest.mark.parametrize(
    ("method", "statement"),
    [
        ("finish", "UPDATE jobs SET status = 'done', note = 'x' WHERE status = 'open'"),
        ("save", "INSERT OR REPLACE INTO jobs VALUES (1)"),
        ("other", "UPDATE jobs SET note = 'status = 1' WHERE status = 'open'"),
        ("other", "SELECT status FROM jobs"),
        ("other", "UPDATE jobs_archive SET status = 1"),
        ("other", "INSERT INTO log SELECT status FROM jobs"),
    ],
)
def test_declared_column_writer_and_near_matches_are_accepted(
    repo: Path, method: str, statement: str
) -> None:
    source = f'class Store:\n  def {method}(self, c): c.execute("{statement}")'
    assert run(repo, FIELDS, {"src/db.py": source})["status"] == "pass"


def test_renamed_owner_loses_its_permission_and_is_listed(repo: Path) -> None:
    source = "class Store:\n  def finish_job(self, c): c.execute('UPDATE jobs SET status = 1')"
    result = run(repo, FIELDS, {"src/db.py": source})
    assert found(result) == [("field:jobs.status", "src/db.py", 2)]
    assert "field:jobs.status -> src/db.py::Store.finish" in result["unused_allowances"]


# --- callers and code areas -------------------------------------------------------------------
@pytest.mark.parametrize(
    "source",
    [
        "def f(db, x): db.save_all(x)",
        "def f(db, x):\n  keep = db.save_all\n  keep(x)",
        "def f(db, x): getattr(db, 'save_all')(x)",
        "from src.db import save_all as quiet",
        "def save_all(x): pass",
    ],
)
def test_whole_record_write_outside_its_callers_is_rejected(repo: Path, source: str) -> None:
    result = run(repo, CALLERS, {"src/metadata.py": source})
    assert {rule for rule, *_ in found(result)} == {"caller:save_all"}


@pytest.mark.parametrize("name", ['"save_" "all"', r'"save\x5fall"'])
def test_name_spelled_only_in_the_parsed_string_is_seen(repo: Path, name: str) -> None:
    source = f"def f(db, x): getattr(db, {name})(x)"
    assert run(repo, CALLERS, {"src/metadata.py": source})["status"] == "violations"


def test_callers_and_mentions_in_prose_are_accepted(repo: Path) -> None:
    files = {
        "src/db.py": "def save_all(x): pass",
        "src/tools/seed.py": "from src.db import save_all\nsave_all(1)",
        "src/doc.py": '"""Never call save_all here."""\n# save_all\ndef save_all_views(): pass',
    }
    assert run(repo, CALLERS, files)["status"] == "pass"


def test_area_may_name_one_function(repo: Path) -> None:
    contract = {"scope": ["src"], "forbidden_in": {"src/s.py::S.set_note*": ["^save$"]}}
    source = (
        "class S:\n"
        "  def set_note(self):\n    def edit(): self.store.save()\n    edit()\n"
        "  def finish(self): self.store.save()\n"
    )
    assert [x[2] for x in found(run(repo, contract, {"src/s.py": source}))] == [3]
    renamed = run(repo, contract, {"src/s.py": source.replace("set_note", "put_note")})
    assert renamed["status"] == "incomplete"  # the rule would otherwise silently cover nothing


def test_waiver_may_name_one_function(repo: Path) -> None:
    contract = {
        "scope": ["src"],
        "retired": ["old"],
        "waivers": [{"match": "retired:old", "path": "src/a.py::keep", "reason": "history"}],
    }
    result = run(repo, contract, {"src/a.py": "def keep(): return 'old'\ndef use(): return 'old'"})
    assert found(result) == [("retired:old", "src/a.py", 2)]


def test_open_column_default_does_not_permit_whole_row_writes(repo: Path) -> None:
    contract = {
        "scope": ["src"],
        "fields": {"jobs": {"any_column": ["src/db.py"], "columns": {"*": ["src/a.py"]}}},
    }
    source = "def f(c):\n  c.execute('UPDATE jobs SET note = 1')\n  c.execute('DELETE FROM jobs')\n"
    assert found(run(repo, contract, {"src/a.py": source})) == [("field:jobs.*", "src/a.py", 3)]


# --- DB-CALLER-OWNER --------------------------------------------------------------------------
def test_docstring_mention_does_not_use_an_allowance(repo: Path) -> None:
    result = run(repo, CALLERS, {"src/db.py": 'def f():\n  """Calls save_all."""\n'})
    assert result["notes"] == []
    assert "caller:save_all -> src/db.py" in result["unused_allowances"]


# --- dynamic SQL ------------------------------------------------------------------------------
BEFORE = """
def rows(c, where): return c.execute(f"SELECT a FROM jobs WHERE {where}")
def build(c, x):
    sql = "SELECT a FROM jobs"
    if x: sql += " WHERE a = 1"
    return c.execute(sql)
"""


def dynamic(repo: Path, before: str, after: str, path: str = "src/a.py") -> dict[str, Any]:
    write(repo, {"src/a.py": before})
    contract = cc.Contract.model_validate({"scope": ["src"], "dynamic_sql": "list.jsonl"})
    listed = cc.check(contract, repo, None, sql_baseline=cc.Counter())["coverage"][
        "sql_limitations"
    ]
    baseline = cc.Counter(map(cc._sql_site_key, cc.sql_sites(listed)))
    (repo / "src/a.py").unlink()
    write(repo, {path: after})
    return cc.check(
        contract,
        repo,
        None,
        sql_baseline=cc.load_sql_baseline(cc.dump_sql_baseline(baseline).encode()),
    )


@pytest.mark.parametrize(
    ("after", "lines"),
    [
        (BEFORE + "def more(c, w): c.execute(f'SELECT a FROM jobs WHERE {w}')\n", [7]),
        (BEFORE + "def more(c, q): c.execute(q)\n", [7]),
        # One old site makes no room for a different new one in the same function.
        (BEFORE.replace("SELECT a FROM jobs WHERE", "DELETE FROM users WHERE"), [2]),
        (BEFORE.replace("{where}", "{where} OR {extra}"), [2]),
        (BEFORE.replace("SELECT a FROM jobs WHERE", "SELECT a, b, c FROM jobs WHERE"), [2]),
        (BEFORE.replace('" WHERE a = 1"', '" UNION SELECT secret FROM users"'), [6]),
        # A second copy of a listed site is a second site.
        (BEFORE.replace("return c.execute(sql)", "return c.execute(sql), c.execute(sql)"), [6]),
        # A statement nobody can read may not move to another function.
        (BEFORE.replace("def build", "def elsewhere"), [6]),
    ],
)
def test_new_dynamic_sql_is_rejected_where_it_is(repo: Path, after: str, lines: list[int]) -> None:
    result = dynamic(repo, BEFORE, after)
    assert found(result) == [("dynamic_sql", "src/a.py", n) for n in lines]


@pytest.mark.parametrize(
    "after",
    [
        BEFORE,
        "\n\n" + BEFORE,
        BEFORE
        + "def ids(c, x): c.execute(f\"SELECT a FROM t WHERE id IN ({','.join('?' * len(x))})\", x)",
        BEFORE + "def ids(c, x):\n    marks = ', '.join('?' for _ in x)\n"
        "    with c:\n        c.execute(f'DELETE FROM t WHERE id IN ({marks})', x)",
        BEFORE + "def tx(c):\n    c.execute('BEGIN IMMEDIATE')\n    c.execute('COMMIT;')",
        BEFORE + "def wait(c, ms): c.execute(f'PRAGMA busy_timeout={ms}')",
    ],
)
def test_listed_and_readable_sql_is_accepted(repo: Path, after: str) -> None:
    assert dynamic(repo, BEFORE, after)["status"] == "pass"


def test_listed_site_may_move_and_removed_sites_are_shown(repo: Path) -> None:
    after = BEFORE.replace("def rows", "def listing")
    moved = dynamic(repo, BEFORE, after)
    assert moved["status"] == "pass"
    assert moved["dynamic_sql"]["moved"] == ["src/a.py::rows -> src/a.py::listing"]
    gone = dynamic(repo, BEFORE, "def nothing(): pass")
    assert gone["status"] == "pass"
    assert len(gone["dynamic_sql"]["unused"]) == 2


def test_readable_ddl_follows_its_text_and_can_move_only_once(repo: Path) -> None:
    before = "def define(c): c.execute('CREATE TABLE jobs (status TEXT)')\n"
    moved = before.replace("define", "new_owner")
    result = dynamic(repo, before, moved)
    assert result["status"] == "pass"
    assert result["dynamic_sql"]["moved"] == ["src/a.py::define -> src/a.py::new_owner"]
    changed = moved.replace("TEXT", "INTEGER")
    assert found(dynamic(repo, before, changed)) == [("dynamic_sql", "src/a.py", 1)]
    copied = moved + moved.replace("new_owner", "another")
    assert len(found(dynamic(repo, before, copied))) == 1


@pytest.mark.parametrize(
    "source",
    [
        "def f(r=c.execute('DELETE FROM jobs')): pass",
        "def f(*, r=c.execute('DELETE FROM jobs')): pass",
        "class A:\n  def f(self, r=c.execute('DELETE FROM jobs')): pass",
        "def g(c):\n  def f(r=c.execute('DELETE FROM jobs')): pass",
        "@register(c.execute('DELETE FROM jobs'))\ndef f(): pass",
        "class A(make(c.execute('DELETE FROM jobs'))): pass",
        "f = lambda r=c.execute('DELETE FROM jobs'): r",
    ],
)
def test_sql_run_when_a_function_is_defined_is_checked(repo: Path, source: str) -> None:
    contract = {"scope": ["src"], "stores": {"jobs": {"writers": ["src/db.py"]}}}
    assert [rule for rule, *_ in found(run(repo, contract, {"src/a.py": source}))] == [
        "store:jobs:writers"
    ]


def test_constant_an_inner_function_rebinds_is_not_trusted(repo: Path) -> None:
    source = (
        "Q = 'SELECT a FROM jobs'\n"
        "def swap():\n    global Q\n    Q = read()\n"
        "def f(c): return c.execute(Q)\n"
    )
    assert found(dynamic(repo, "", source)) == [("dynamic_sql", "src/a.py", 5)]


def test_unreadable_default_argument_sql_is_listed(repo: Path) -> None:
    result = dynamic(repo, BEFORE, BEFORE + "def f(r=c.execute(query)): pass\n")
    assert found(result) == [("dynamic_sql", "src/a.py", 7)]


def test_listed_execute_reference_may_not_move(repo: Path) -> None:
    before = "def f(c): return c.execute\n"
    result = dynamic(repo, before, before.replace("def f", "def g"))
    assert found(result) == [("dynamic_sql", "src/a.py", 1)]


@pytest.mark.parametrize(
    ("before", "old", "new"),
    [
        (
            "def f(c):\n  parts = []\n  parts.append('DELETE FROM a')\n"
            "  c.execute(' '.join(parts))\n",
            "FROM a",
            "FROM b",
        ),
        (f"def f(c): c.execute(load('{'x' * 200}a'))\n", "a'))", "b'))"),
    ],
    ids=["list-append", "past-the-shown-prefix"],
)
def test_changing_how_unread_sql_is_built_makes_it_new(
    repo: Path, before: str, old: str, new: str
) -> None:
    assert dynamic(repo, before, before)["status"] == "pass"
    assert dynamic(repo, before, before.replace(old, new))["status"] == "violations"


@pytest.mark.parametrize(
    "call",
    ["c.executescript(f'PRAGMA user_version={v}')", "run = c.execute\n  run(f'PRAGMA x={v}')"],
    ids=["script", "alias"],
)
def test_pragma_allowance_is_only_for_a_direct_execute(repo: Path, call: str) -> None:
    result = dynamic(repo, "", f"def f(c, v):\n  {call}\n")
    assert [rule for rule, *_ in found(result)] == ["dynamic_sql"]


@pytest.mark.parametrize("call", ["run = c.execute\n  run(q)", "apply(c.execute, q)"])
def test_unread_indirect_sql_blocks_a_fields_only_contract(repo: Path, call: str) -> None:
    result = run(repo, FIELDS, {"src/a.py": f"def f(c, q):\n  {call}\n"})
    assert result["status"] == "incomplete"


# --- input the rules cannot use ---------------------------------------------------------------
@pytest.mark.parametrize("contract", [CONNECT, FIELDS, CALLERS])
@pytest.mark.parametrize(
    "content",
    [
        "def broken(:\n",
        b"x = '\xff\xfe'\n",
        b"x = 1\0",
        "x = " + "(" * 5000 + ")" * 5000,
        "x = " + "-" * 200_000 + "1",
        "# " + "a" * cc.MAX_BYTES,
    ],
    ids=["syntax", "encoding", "null", "nesting", "recursion", "oversized"],
)
def test_unusable_source_is_a_coverage_error(
    repo: Path, contract: dict[str, Any], content: str | bytes
) -> None:
    result = run(repo, contract, {"src/ok.py": "x = 1", "src/bad.py": content})
    assert (result["status"], result["violations"]) == ("incomplete", [])
    assert "src/bad.py" in result["analysis_errors"][0]


@pytest.mark.parametrize(
    "rule",
    [
        {"connections": {"owners": [{"at": "src/a.py", "store": "x"}]}},
        {"connections": {"owners": [{"at": "", "store": "x", "reason": "y"}]}},
        {"connections": {"allow": ["src"]}},
        {"fields": {"jobs": {"columns": {}}}},
        {"fields": {"jobs": ["status"]}},
        {"callers": {"save": "src/db.py"}},
        {"callers": {}},
        {"dynamic_sql": ["a"]},
    ],
)
def test_malformed_rule_is_exit_2_not_a_pass(repo: Path, rule: dict[str, Any]) -> None:
    write(repo, {"src/a.py": "x = 1", "c.yaml": yaml.safe_dump({"scope": ["src"], **rule})})
    assert cc.main(["--contract", str(repo / "c.yaml"), "--repo", str(repo)]) == 2


@pytest.mark.parametrize("line", ["not json", "[1]", '{"file": "a"}', "3"])
def test_malformed_or_missing_sql_list_is_exit_2(repo: Path, line: str) -> None:
    write(repo, {"src/a.py": "x = 1", "c.yaml": "scope: [src]\ndynamic_sql: list.jsonl\n"})
    argv = ["--contract", str(repo / "c.yaml"), "--repo", str(repo)]
    assert cc.main(argv) == 2
    write(repo, {"list.jsonl": line})
    assert cc.main(argv) == 2


def test_exit_status_and_output_stay_bounded(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = "import sqlite3\n" + "sqlite3.connect('x')\n" * 3000
    contract = {**CONNECT, "dynamic_sql": "list.jsonl"}
    body += "".join(f"c.execute(q{n} + '{'y' * 4000}')\n" for n in range(200))
    write(repo, {"src/a.py": body, "c.yaml": yaml.safe_dump(contract), "list.jsonl": ""})
    argv = ["--contract", str(repo / "c.yaml"), "--repo", str(repo), "--json", str(repo / "r.json")]
    assert cc.main(argv) == 1
    assert len(capsys.readouterr().out) < 20_000
    assert len(json.loads((repo / "r.json").read_text())["violations"]) == 3200
