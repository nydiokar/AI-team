"""Architecture contract checker: does the code at a revision match the end state a job declared?

A job (dispatch packet, design doc) states its intended end state as a fenced ```arch-contract YAML block:

    scope: [src, scripts]            # path prefixes checked (default: whole repo)
    exclude: [src/legacy_tests]      # path prefixes/globs skipped
    retired: [old_send, arm_group]   # names that must be gone: no def, reference, import or string use
    retired_patterns: ['^run_managed_']  # same, as regexes over identifier tokens
    forbidden_in:                    # layering: tokens that must not appear under one area (prefix or glob)
      src/backends: ['^timeout_seconds$', {pattern: '^managed$', kinds: [def, ref]}]   # str = every kind
    stores:                          # who may touch a table (file globs or 'path::qualname' globs)
      outbox: {writers: [src/db.py], readers: [src/db.py]}   # [] = nobody; key absent = unconstrained
      '*': {writers: [src/db.py]}    # every table without its own entry
    connections:                     # who may open a database connection
      constructors: [src.db.Store]   # besides the built-in drivers
      read_only: ['scripts/*']       # may open one when the source shows uri=True and mode=ro
      owners: [{at: 'src/db.py::Store._conn', store: controller, reason: 'the pooled connection'}]
    fields:                          # who may write a column
      jobs: {any_column: ['src/db.py::Store.insert'], columns: {status: ['src/db.py::Store.finish']}}
    callers: {insert_raw: ['src/db.py::Store.insert']}   # who may name a function: call, alias, import or string
    named_in: ['scripts/lint/*.py']  # may hold a `callers` name as a string, but not reference it
    dynamic_sql: dynamic_sql.jsonl   # reviewed list of SQL this check cannot read; others fail
    enforce: true                    # policy_gate.py checks this packet on every pull request
    waivers:                         # explicit, reasoned exceptions; always printed
      - {match: 'retired:arm_group', path: 'src/db.py', reason: 'down-migration only, removed by JOB-12'}

The check is a pure function of the files at the revision: Python via AST tokens (definitions, references,
imports, string literals; docstrings are reported as notes, comments ignored), any other text file by identifier
tokens per line, and SQL table access via `pyast_adapter.data_access`. No LLM, no graph service.

Exit codes: 0 contract met, 1 violations, 2 contract or input error.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from connection_sites import connection_sites, may_open  # noqa: E402
from pyast_adapter import (  # noqa: E402
    ANY_COLUMN,
    SQL_ATTACH,
    child_nodes,
    class_sql_bindings,
    sql_analysis,
    sql_bindings,
    sql_rebound_names,
    sql_sink_aliases,
    sql_wrappers,
    walk,
)
from run_result import AuditRun, RunError, atomic_json  # noqa: E402

TOKEN: re.Pattern[str] = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# SQL names ignore case, so a contract spells each one way.
SQL_NAME: re.Pattern[str] = re.compile(r"[a-z_][a-z0-9_]*|\*")
CHANGE_HELP: str = (
    "What to do: fix the code, or follow "
    'agents/skills/architecture-pathway-audit/README.md, "Change a rule".'
)
BLOCK: re.Pattern[str] = re.compile(r"^```arch-contract[ \t]*\n(.*?)^```", re.M | re.S)
MAX_BYTES: int = 2_000_000
# Exit 2. Anything that escapes would end Python with status 1, which means "violations".
INPUT_ERRORS: tuple[type[Exception], ...] = (
    ValueError,
    TypeError,
    KeyError,
    OSError,
    RecursionError,
    MemoryError,
    subprocess.SubprocessError,
    yaml.YAMLError,
)
LIMITS: list[str] = [
    "Static only: names built at runtime (string concatenation, computed getattr) are not seen.",
    "SQL checks cover supported static statements at execution sites; unresolved forms are listed in coverage.",
    "Python comments are ignored; docstring mentions are listed as notes, not violations.",
]


def _named(names: Iterable[str], allowed: re.Pattern[str]) -> None:
    for name in names:
        if not allowed.fullmatch(name):
            raise ValueError(f"{name!r} is not a usable name here: expected {allowed.pattern}")


class _Loader(yaml.SafeLoader):
    """YAML keeps the last of two equal keys without a word. A contract may not rely on that."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        keys: Counter[str] = Counter(
            key.value for key, _ in node.value if isinstance(key, yaml.ScalarNode)
        )
        if twice := sorted(key for key, count in keys.items() if count > 1):
            raise ValueError(f"line {node.start_mark.line + 1}: key given twice: {twice}")
        return super().construct_mapping(node, deep=deep)


class StoreRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    writers: list[str] | None = None
    readers: list[str] | None = None

    @model_validator(mode="after")
    def _requires_constraint(self) -> StoreRule:
        if self.readers is None and self.writers is None:
            raise ValueError("store rule needs an explicit reader or writer constraint")
        return self


class Waiver(BaseModel):
    model_config = ConfigDict(extra="forbid")
    match: str
    path: str = "*"
    reason: str = Field(min_length=1)


KINDS: frozenset[str] = frozenset({"def", "ref", "import", "string", "text"})


class Forbidden(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pattern: str
    kinds: list[str] = sorted(KINDS)

    @field_validator("pattern")
    @classmethod
    def _compiles(cls, v: str) -> str:
        re.compile(v)
        return v

    @field_validator("kinds")
    @classmethod
    def _known(cls, v: list[str]) -> list[str]:
        if not v or set(v) - KINDS:
            raise ValueError(f"kinds must be a non-empty subset of {sorted(KINDS)}")
        return v


class ConnectionOwner(BaseModel):
    model_config = ConfigDict(extra="forbid")
    at: str = Field(min_length=1)
    store: str = Field(min_length=1)
    reason: str = Field(min_length=1)


class ConnectionRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    constructors: list[str] = []
    read_only: list[str] = []
    owners: list[ConnectionOwner] = []


class FieldRule(BaseModel):
    """``any_column`` may write the whole row or columns chosen at runtime. A column listed
    under ``columns`` belongs to its writers; ``*`` there covers every other column."""

    model_config = ConfigDict(extra="forbid")
    any_column: list[str] = []
    columns: dict[str, list[str]] = Field(min_length=1)


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: list[str] = ["."]
    exclude: list[str] = []
    retired: list[str] = []
    retired_patterns: list[str] = []
    forbidden_in: dict[str, list[Forbidden]] = {}
    stores: dict[str, StoreRule] = {}
    connections: ConnectionRule | None = None
    fields: dict[str, FieldRule] = {}
    callers: dict[str, list[str]] = {}
    named_in: list[str] = []
    dynamic_sql: str | None = None
    waivers: list[Waiver] = []
    enforce: bool = False

    @field_validator("scope")
    @classmethod
    def _nonempty_scope(cls, paths: list[str]) -> list[str]:
        if not paths or any(not path.strip() for path in paths):
            raise ValueError("scope must declare at least one non-empty path")
        return paths

    @field_validator("retired")
    @classmethod
    def _identifiers(cls, names: list[str]) -> list[str]:
        _named(names, TOKEN)
        return names

    @field_validator("stores", "fields", "callers")
    @classmethod
    def _names(cls, rules: dict[str, Any], info: ValidationInfo) -> dict[str, Any]:
        """A name the check would never match protects nothing, so it is refused."""
        _named(rules, TOKEN if info.field_name == "callers" else SQL_NAME)
        if info.field_name == "fields" and "*" in rules:
            raise ValueError("fields has no '*' entry: name each table")
        for rule in rules.values() if info.field_name == "fields" else ():
            _named(rule.columns, SQL_NAME)
        return rules

    @field_validator("retired_patterns")
    @classmethod
    def _compiles(cls, v: list[str]) -> list[str]:
        for p in v:
            re.compile(p)
        return v

    @field_validator("forbidden_in", mode="before")
    @classmethod
    def _plain_patterns(cls, v: Any) -> Any:
        """A plain string entry means the pattern applies to every kind."""
        return (
            {a: [{"pattern": p} if isinstance(p, str) else p for p in ps] for a, ps in v.items()}
            if isinstance(v, dict)
            else v
        )

    @model_validator(mode="after")
    def _asserts_something(self) -> Contract:
        if not (
            self.retired
            or self.retired_patterns
            or any(self.forbidden_in.values())
            or self.stores
            or self.connections
            or self.fields
            or self.callers
            or self.dynamic_sql
        ):
            raise ValueError(
                "contract asserts nothing (no retired, retired_patterns, forbidden_in, stores, "
                "connections, fields, callers or dynamic_sql)"
            )
        return self

    def store_owners(self, table: str, role: str) -> list[str] | None:
        """Who may read or write a table; None is anybody. A table's own entry replaces ``*``."""
        return getattr(self.stores.get(table, self.stores.get("*")), role, None)

    def column_owners(self, table: str, column: str) -> list[str] | None:
        """Who may write one column, besides the table's ``any_column``; None is anybody."""
        rule: FieldRule | None = self.fields.get(table)
        return rule.columns.get(column, rule.columns.get("*")) if rule else None


def load_contract(path: Path) -> Contract:
    """Contract from a .md packet (its single ```arch-contract block) or a plain YAML file."""
    return parse_contract(path, path.read_bytes())


def parse_contract(path: Path, data: bytes) -> Contract:
    text: str = data.decode("utf-8")
    if path.suffix.lower() == ".md":
        blocks: list[str] = BLOCK.findall(text)
        if len(blocks) != 1:
            raise ValueError(
                f"{path}: expected exactly one ```arch-contract block, found {len(blocks)}"
            )
        text = blocks[0]
    return Contract.model_validate(yaml.load(text, Loader=_Loader) or {})


type SqlSite = tuple[str, str, str, str]  # file, function, what is unresolved, statement identity


def load_sql_baseline(data: bytes) -> Counter[SqlSite]:
    """One JSON object per line. A site that occurs twice in a function is listed twice."""
    sites: Counter[SqlSite] = Counter()
    for number, line in enumerate(data.decode("utf-8").splitlines(), 1):
        entry: Any = json.loads(line)
        if not isinstance(entry, dict) or set(entry) != {"file", "function", "detail", "sql"}:
            raise ValueError(f"dynamic SQL baseline line {number}: unexpected fields")
        sites[(entry["file"], entry["function"], entry["detail"], entry["sql"])] += 1
    return sites


def dump_sql_baseline(sites: Counter[SqlSite]) -> str:
    return "".join(
        json.dumps(dict(zip(("file", "function", "detail", "sql"), site, strict=True))) + "\n"
        for site in sorted(sites.elements())
    )


def _occ(token: str, kind: str, rel: str, line: int, qual: str = "") -> dict[str, Any]:
    where: dict[str, str] = {"where": f"{rel}::{qual}"} if qual else {}
    return {"token": token, "kind": kind, "file": rel, "line": line, **where}


def scan_text(text: str, rel: str) -> list[dict[str, Any]]:
    return [
        _occ(t, "text", rel, i)
        for i, ln in enumerate(text.splitlines(), 1)
        for t in sorted(set(TOKEN.findall(ln)))
    ]


def _docstring_ids(tree: ast.AST) -> set[int]:
    out: set[int] = set()
    for n in walk(tree):
        if (
            isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and n.body
        ):
            first: ast.stmt = n.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                out.add(id(first.value))
    return out


def _accesses(
    tree: ast.Module, rel: str, sql_limits: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    bindings = sql_bindings(tree)
    sinks = sql_sink_aliases(tree)
    wrappers = sql_wrappers(tree)
    rebound = sql_rebound_names(tree)
    attributes = class_sql_bindings(tree, bindings)

    def visit(node: ast.AST, qual: str) -> None:
        accesses, limits = sql_analysis(
            node, bindings, sinks, wrappers, rebound, attributes.get(node)
        )
        for access in accesses:
            out.append({"where": f"{rel}::{qual}", "file": rel, **access})
        if sql_limits is not None:
            sql_limits.extend({"file": rel, "function": qual, **item} for item in limits)
        for child in _child_defs(node):
            visit(child, child.name if qual == "<module>" else f"{qual}.{child.name}")

    visit(tree, "<module>")
    return out


def _child_defs(node: ast.AST) -> list[ast.AST]:
    """Defs directly owned by node (through any non-def statements, not through nested defs)."""
    found: list[ast.AST] = []
    stack: list[ast.AST] = list(child_nodes(node))
    while stack:
        n: ast.AST = stack.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            found.append(n)
        else:
            stack.extend(child_nodes(n))
    return sorted(found, key=lambda d: d.lineno)


def scan_python(
    source: str,
    rel: str,
    *,
    parse_errors: list[str] | None = None,
    sql_limits: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Token and SQL evidence. A text fallback contributes diagnostics only."""
    try:
        tree: ast.Module = ast.parse(source, filename=rel)
    except SyntaxError:
        if parse_errors is not None:
            parse_errors.append(rel)
        return scan_text(source, rel), []
    return _tokens(tree, rel)[0], _sql_facts(tree, source, rel, sql_limits)


def _sql_facts(
    tree: ast.Module, source: str, rel: str, sql_limits: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    return _accesses(tree, rel, sql_limits) if "execute" in source else []


_LOOKUPS: frozenset[str] = frozenset({"getattr", "attrgetter", "methodcaller", "__getattribute__"})


def _tokens(
    tree: ast.Module, rel: str, wanted: Callable[[str], bool] = lambda token: True
) -> tuple[list[dict[str, Any]], frozenset[str]]:
    """Identifier tokens a contract asks about, and every 'path::qualname' in the file."""
    docs: set[int] = _docstring_ids(tree)
    looked_up: set[int] = set()  # names a call such as getattr(x, "name") turns into a reference
    uniq: dict[tuple[str, str, int], dict[str, Any]] = {}
    quals: set[str] = {f"{rel}::<module>"}
    stack: list[tuple[ast.AST, str]] = [(tree, "<module>")]
    while stack:
        n, qual = stack.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            qual = n.name if qual == "<module>" else f"{qual}.{n.name}"
            quals.add(f"{rel}::{qual}")
        stack.extend((child, qual) for child in child_nodes(n))
        found: list[tuple[str, str]] = []
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            found = [(n.name, "def")]
        elif isinstance(n, ast.arg):
            found = [(n.arg, "def")]
        elif isinstance(n, ast.Name):
            found = [(n.id, "ref")]
        elif isinstance(n, ast.Attribute):
            found = [(n.attr, "ref")]
        elif isinstance(n, ast.keyword) and n.arg:
            found = [(n.arg, "ref")]
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            mods: list[str] = [getattr(n, "module", None) or ""] + [
                x for a in n.names for x in (a.name, a.asname or "")
            ]
            found = [(t, "import") for m in mods for t in TOKEN.findall(m)]
        elif isinstance(n, ast.Call):
            called: str = getattr(n.func, "attr", getattr(n.func, "id", ""))
            looked_up |= {id(arg) for arg in n.args} if called in _LOOKUPS else set()
        elif isinstance(n, ast.Constant) and isinstance(n.value, str):
            kind: str = "doc" if id(n) in docs else "string"
            found = [(t, kind) for t in TOKEN.findall(n.value)]
            if id(n) in looked_up:
                found += [(t, "ref") for t, _ in found]
        line: int = getattr(n, "lineno", 0)
        for token, kind in found:
            if wanted(token):
                uniq[(token, kind, line)] = _occ(token, kind, rel, line, qual)
    return list(uniq.values()), frozenset(quals)


class FileFacts(NamedTuple):
    """What the rules need from one file."""

    occurrences: list[dict[str, Any]] = []
    quals: frozenset[str] = frozenset()
    accesses: list[dict[str, Any]] = []
    sql_limits: list[dict[str, Any]] = []
    connections: list[dict[str, Any]] = []
    connection_limits: list[dict[str, Any]] = []
    unparsed: bool = False


class FactCache:
    """Facts by path and blob, so contracts and revisions that share a file parse it once.

    Only tokens that one of the contracts asks about are kept.
    """

    def __init__(self, contracts: Iterable[Contract]) -> None:
        self._facts: dict[tuple[str, bytes], FileFacts] = {}
        self._asked: dict[str, bool] = {}
        self._constructors: set[str] = set()
        patterns: set[str] = set()
        for contract in contracts:
            self._asked |= dict.fromkeys([*contract.retired, *contract.callers], True)
            patterns |= set(contract.retired_patterns)
            patterns |= {rule.pattern for rules in contract.forbidden_in.values() for rule in rules}
            if contract.connections:
                self._constructors |= set(contract.connections.constructors)
        self._patterns: list[re.Pattern[str]] = [re.compile(p) for p in patterns]

    def _wanted(self, token: str) -> bool:
        if token not in self._asked:
            self._asked[token] = any(p.search(token) for p in self._patterns)
        return self._asked[token]

    def facts(self, path: str, digest: bytes, text: str) -> FileFacts:
        key: tuple[str, bytes] = (path, digest)
        if key not in self._facts:
            self._facts[key] = self._read(text, path)
        return self._facts[key]

    def _read(self, text: str, rel: str) -> FileFacts:
        if not rel.endswith((".py", ".pyi")):
            return FileFacts([o for o in scan_text(text, rel) if self._wanted(o["token"])])
        limits: list[dict[str, Any]] = []
        try:
            tree: ast.Module = ast.parse(text, filename=rel)
            occurrences, quals = _tokens(tree, rel, self._wanted)
            accesses: list[dict[str, Any]] = _sql_facts(tree, text, rel, limits)
            sites, unresolved = (
                connection_sites(tree, self._constructors)
                if may_open(text, self._constructors)
                else ([], [])
            )
        except (SyntaxError, RecursionError, MemoryError):
            plain: list[dict[str, Any]] = [
                o for o in scan_text(text, rel) if self._wanted(o["token"])
            ]
            return FileFacts(plain, unparsed=True)
        attached: list[dict[str, Any]] = [
            {
                "constructor": "ATTACH DATABASE",
                "line": x["line"],
                "qual": x["function"],
                "ro": False,
            }
            for x in limits
            if x["detail"] == SQL_ATTACH
        ]
        return FileFacts(
            occurrences,
            quals,
            accesses,
            limits,
            [{"file": rel, "where": f"{rel}::{x['qual']}", **x} for x in sites + attached],
            [{"file": rel, **x} for x in unresolved],
        )


def _git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(
        ["git", "-C", str(repo), *args], input=data, check=True, capture_output=True, timeout=60
    ).stdout


def _files(repo: Path, rev: str | None, scope: list[str]) -> Iterator[tuple[str, bytes | None]]:
    """Bounded blobs for every selected path. None denotes unsupported input."""
    spec: list[str] = [] if "." in scope else scope
    if rev is None:
        names: list[str] = [
            p
            for p in _git(
                repo,
                "--literal-pathspecs",
                "ls-files",
                "-z",
                "-co",
                "--exclude-standard",
                "--",
                *spec,
            )
            .decode("utf-8")
            .split("\0")
            if p
        ]
        for rel in sorted(set(names)):
            path: Path = repo / rel
            if path.is_symlink() or not path.resolve().is_relative_to(repo):
                yield rel, None
            elif path.is_file():
                with path.open("rb") as stream:
                    data: bytes = stream.read(MAX_BYTES + 1)
                yield rel, data if len(data) <= MAX_BYTES else None
            elif path.exists():
                yield rel, None
        return
    records: list[str] = (
        _git(
            repo,
            "--literal-pathspecs",
            "ls-tree",
            "-r",
            "-z",
            "-l",
            rev,
            "--",
            *spec,
        )
        .decode()
        .split("\0")
    )
    entries: list[tuple[str, str | None]] = []
    for record in filter(None, records):
        meta, path = record.split("\t", 1)
        mode, object_type, oid, size = meta.split()
        allowed = object_type == "blob" and mode in ("100644", "100755") and int(size) <= MAX_BYTES
        entries.append((path, oid if allowed else None))
    entries.sort()
    for start in range(0, len(entries), 16):
        batch = entries[start : start + 16]
        oids = "".join(f"{oid}\n" for _, oid in batch if oid is not None).encode("ascii")
        raw: bytes = _git(repo, "cat-file", "--batch", data=oids) if oids else b""
        pos: int = 0
        for path, oid in batch:
            if oid is None:
                yield path, None
                continue
            nl: int = raw.index(b"\n", pos)
            head: list[bytes] = raw[pos:nl].split()
            if len(head) != 3 or head[:2] != [oid.encode(), b"blob"]:
                raise ValueError(f"Git blob unavailable: {path}")
            blob_end: int = nl + 1 + int(head[2])
            yield path, raw[nl + 1 : blob_end]
            pos = blob_end + 1


def _excluded(path: str, exclude: list[str]) -> bool:
    return any(
        fnmatch(path, e) or path == e.rstrip("/") or path.startswith(e.rstrip("/") + "/")
        for e in exclude
    )


def _allowed(acc: dict[str, Any], globs: Iterable[str]) -> bool:
    return any(fnmatch(acc["file"], g) or fnmatch(acc.get("where", ""), g) for g in globs)


def _in_area(occ: dict[str, Any], area: str) -> bool:
    """An area is a path prefix or glob, or a 'path::qualname' glob naming code inside a file."""
    if "::" in area:
        return fnmatch(occ.get("where", ""), area)
    return _excluded(occ["file"], [area])


def _violation(rule: str, token: str, kind: str, site: dict[str, Any]) -> dict[str, Any]:
    kept: dict[str, Any] = {
        k: site[k] for k in ("file", "line", "where", "declaration_lines", "dynamic") if k in site
    }
    return {"rule": rule, "token": token, "kind": kind, **kept}


class Ownership:
    """The owner rules of one contract. Remembers which allowances were used."""

    def __init__(self, contract: Contract) -> None:
        self.contract: Contract = contract
        self.unused: set[tuple[str, str]] = set()
        for name, rule in contract.stores.items():
            self._declare(f"store:{name}:writers", rule.writers)
            self._declare(f"store:{name}:readers", rule.readers)
        for name, field in contract.fields.items():
            self._declare(f"field:{name}.*", field.any_column)
            for column, writers in field.columns.items():
                self._declare(f"field:{name}.{column}", writers)
        for name, owners in contract.callers.items():
            self._declare(f"caller:{name}", owners)
        self._declare("named_in", contract.named_in)
        if contract.connections:
            self._declare("connection", [o.at for o in contract.connections.owners])
            self._declare("connection:read_only", contract.connections.read_only)

    def _declare(self, rule: str, globs: list[str] | None) -> None:
        self.unused |= {(rule, glob) for glob in globs or []}

    def _permits(self, rule: str, globs: list[str], site: dict[str, Any]) -> bool:
        used: list[str] = [glob for glob in globs if _allowed(site, [glob])]
        self.unused -= {(rule, glob) for glob in used}
        return bool(used)

    def access(self, a: dict[str, Any]) -> list[dict[str, Any]]:
        hits: list[dict[str, Any]] = []
        role: str = "writers" if a["mode"] == "write" else "readers"
        key: str = a["table"] if a["table"] in self.contract.stores else "*"
        globs: list[str] | None = self.contract.store_owners(a["table"], role)
        if globs is not None and not self._permits(f"store:{key}:{role}", globs, a):
            hits.append(_violation(f"store:{a['table']}:{role}", a["table"], a["mode"], a))
        field: FieldRule | None = self.contract.fields.get(a["table"])
        if field is None or a["mode"] != "write":
            return hits
        if self._permits(f"field:{a['table']}.*", field.any_column, a):
            return hits
        for column in a.get("columns") or [ANY_COLUMN]:
            rule: str = f"field:{a['table']}.{column}"
            key = column if column in field.columns else ANY_COLUMN
            globs = self.contract.column_owners(a["table"], column)
            if column == ANY_COLUMN:  # any_column decided this above
                hits.append(_violation(rule, "any column", a["op"], a))
            elif globs is not None and not self._permits(f"field:{a['table']}.{key}", globs, a):
                hits.append(_violation(rule, column, a["op"], a))
        return hits

    def occurrence(self, o: dict[str, Any]) -> list[dict[str, Any]]:
        owners: list[str] | None = self.contract.callers.get(o["token"])
        rule: str = f"caller:{o['token']}"
        if owners is None or o["kind"] == "doc" or self._permits(rule, owners, o):
            return []
        if o["kind"] == "string" and self._permits("named_in", self.contract.named_in, o):
            return []
        return [{"rule": rule, **o}]

    def connection(self, site: dict[str, Any]) -> list[dict[str, Any]]:
        rules: ConnectionRule | None = self.contract.connections
        if rules is None or self._permits("connection", [o.at for o in rules.owners], site):
            return []
        if site["ro"] and self._permits("connection:read_only", rules.read_only, site):
            return []
        name: str = site["constructor"]
        return [_violation(f"connection:{name}", name, "open", site)]


def sql_sites(limitations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One entry per execution. Further reasons for the same execution carry no identity."""
    return [x for x in limitations if "sql" in x]


def may_move(sql: str) -> bool:
    """Only entries with a statement identity can follow the statement to another owner."""
    return bool(sql) and not sql.startswith("unknown table <- ")


def _sql_site_key(item: dict[str, Any]) -> SqlSite:
    return item["file"], item["function"], item["detail"], item["sql"]


def _dynamic_sql(
    limitations: list[dict[str, Any]], baseline: Counter[SqlSite]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], Counter[SqlSite]]:
    """(new sites, moved sites, unused entries).

    A site whose tables are known may move: it matches an entry with the same identity whose
    old place no longer has it. One whose statement is unread must be listed where it is.
    """
    left: Counter[SqlSite] = Counter(baseline)
    unmatched: list[dict[str, Any]] = []
    for item in sql_sites(limitations):
        if left[_sql_site_key(item)] > 0:
            left[_sql_site_key(item)] -= 1
        else:
            unmatched.append(item)
    left = +left
    new: list[dict[str, Any]] = []
    moved: list[dict[str, Any]] = []
    for item in unmatched:
        former: SqlSite | None = None
        if may_move(item["sql"]):
            former = next((e for e in left if e[2:] == (item["detail"], item["sql"])), None)
        if former is None:
            new.append(item)
        else:
            left = left - Counter([former])
            moved.append({**item, "from": f"{former[0]}::{former[1]}"})
    return new, moved, left


def relist(
    limitations: list[dict[str, Any]], baseline: Counter[SqlSite], how: str
) -> Counter[SqlSite]:
    """``add`` lists what is missing and keeps the rest, so the list fits the code before and
    after a change. ``prune`` drops what no code uses and adds nothing."""
    new, moved, unused = _dynamic_sql(limitations, baseline)
    if how == "add":
        return baseline + Counter(map(_sql_site_key, new))
    kept: Counter[SqlSite] = baseline - unused
    for item in moved:
        file, function = item["from"].split("::", 1)
        kept[(file, function, item["detail"], item["sql"])] -= 1
        kept[_sql_site_key(item)] += 1
    return +kept


def check(
    contract: Contract,
    repo: Path,
    rev: str | None,
    *,
    run: AuditRun | None = None,
    generated_report: str | None = None,
    sql_baseline: Counter[SqlSite] | None = None,
    cache: FactCache | None = None,
) -> dict[str, Any]:
    run = run or AuditRun()
    run.requested_scope = contract.scope
    run.stage = "coverage"
    scope: list[str] = [
        PurePosixPath(path).as_posix()
        for path in contract.scope
        if path.strip()
        and not PurePosixPath(path).is_absolute()
        and ".." not in PurePosixPath(path).parts
    ]
    files = _files(repo, rev, scope) if scope else iter(())
    cov: dict[str, Any] = {
        "files": 0,
        "python": 0,
        "text": 0,
        "skipped": [],
        "parse_errors": [],
        "excluded": [],
        "uncovered_scopes": [],
        "uncovered_forbidden_areas": [],
        "sql_limitations": [],
        "generated_report": generated_report,
    }
    facts: list[FileFacts] = []
    memo: FactCache = cache or FactCache([contract])
    scanned: list[str] = []
    source = hashlib.sha256()
    for path, blob in files:
        if path == generated_report or _excluded(path, contract.exclude):
            cov["excluded"].append(path)
            continue
        if blob is None:
            cov["skipped"].append(path)
            continue
        digest: bytes = hashlib.sha256(blob).digest()
        source.update(json.dumps(path).encode() + b"\0" + digest)
        # A name with '::' could pass for the 'path::qualname' of an owner.
        if len(blob) > MAX_BYTES or b"\0" in blob or "::" in path:
            cov["skipped"].append(path)
            continue
        try:
            text: str = blob.decode("utf-8-sig")  # Strip a legal Python BOM before AST parsing.
        except UnicodeError:
            cov["skipped"].append(path)
            continue
        scanned.append(path)
        cov["files"] += 1
        cov["python" if path.endswith((".py", ".pyi")) else "text"] += 1
        found: FileFacts = memo.facts(path, digest, text)
        facts.append(found)
        cov["sql_limitations"] += found.sql_limits
        if found.unparsed:
            cov["parse_errors"].append(path)

    run.source_sha256 = source.hexdigest()
    run.effective_scope = [
        s for s in scope if any(s == "." or p == s or p.startswith(s + "/") for p in scanned)
    ]
    cov["uncovered_scopes"] = [
        path
        for path in contract.scope
        if PurePosixPath(path).as_posix() not in run.effective_scope or not path.strip()
    ]
    cov["uncovered_forbidden_areas"] = [
        area
        for area in contract.forbidden_in
        if not (
            any(fnmatch(qual, area) for f in facts for qual in f.quals)
            if "::" in area
            else any(_excluded(p, [area]) for p in scanned)
        )
    ]
    if not scanned:
        run.errors.append(RunError(stage="coverage", detail="no files scanned"))
    for kind in ("uncovered_scopes", "uncovered_forbidden_areas", "skipped", "parse_errors"):
        if cov[kind]:
            run.errors.append(RunError(stage="coverage", detail=f"{kind}: {', '.join(cov[kind])}"))

    retired: set[str] = set(contract.retired)
    pats: list[tuple[str, re.Pattern[str]]] = [
        (p, re.compile(p)) for p in contract.retired_patterns
    ]
    areas: list[tuple[str, str, re.Pattern[str], set[str]]] = [
        (a, f.pattern, re.compile(f.pattern), set(f.kinds))
        for a, fs in contract.forbidden_in.items()
        for f in fs
    ]
    hits: list[dict[str, Any]] = []
    owners = Ownership(contract)
    for o in (o for f in facts for o in f.occurrences):
        rules: list[str] = (
            ([f"retired:{o['token']}"] if o["token"] in retired else [])
            + [f"retired_pattern:{p}" for p, rx in pats if rx.search(o["token"])]
            + [
                f"forbidden_in:{a}:{p}"
                for a, p, rx, ks in areas
                if o["kind"] in ks and _in_area(o, a) and rx.search(o["token"])
            ]
        )
        hits += [{"rule": r, **o} for r in rules] + owners.occurrence(o)
    for f in facts:
        hits += [hit for a in f.accesses for hit in owners.access(a)]
        hits += [hit for site in f.connections for hit in owners.connection(site)]
    if contract.connections and (escaped := [x for f in facts for x in f.connection_limits]):
        shown: list[str] = [f"{x['file']}:{x['line']} ({x['detail']})" for x in escaped]
        run.errors.append(
            RunError(stage="coverage", detail=f"unresolved database driver use: {_some(shown)}")
        )
    moved: list[dict[str, Any]] = []
    unused_sql: Counter[SqlSite] = Counter()
    unlisted: list[dict[str, Any]] = []
    if contract.dynamic_sql:
        if sql_baseline is None:
            raise ValueError(f"dynamic SQL baseline {contract.dynamic_sql} was not loaded")
        unlisted, moved, unused_sql = _dynamic_sql(cov["sql_limitations"], sql_baseline)
        hits += [
            {
                **_violation("dynamic_sql", x["sql"] or x["detail"], "new", x),
                "where": f"{x['file']}::{x['function']}",
            }
            for x in unlisted
        ]

    violations: list[dict[str, Any]] = []
    waived: list[dict[str, Any]] = []
    notes: list[dict[str, Any]] = []
    for h in sorted(hits, key=lambda h: (h["rule"], h["file"], h["line"], h["kind"])):
        w: Waiver | None = next(
            (w for w in contract.waivers if fnmatch(h["rule"], w.match) and _allowed(h, [w.path])),
            None,
        )
        if h["kind"] == "doc":
            notes.append(h)
        elif w is not None:
            waived.append({**h, "reason": w.reason})
        else:
            violations.append(h)
    # Direct dynamic SQL is common and stays listed, not failing. An execute method that
    # is aliased or passed on with SQL we cannot read would let any access through, so a
    # contract that governs stores cannot be certified over it.
    indirect: list[str] = sorted(
        {f"{x['file']}:{x['line']}" for x in cov["sql_limitations"] if x.get("indirect")}
    )
    if (contract.stores or contract.fields) and indirect:
        detail: str = f"unresolved indirect SQL: {_some(indirect)}"
        run.errors.append(RunError(stage="coverage", detail=detail))
    run.status = "incomplete" if run.errors else "completed"
    run.stage = "coverage" if run.errors else "assertions"
    status = "incomplete" if run.errors else ("violations" if violations else "pass")
    return {
        "ok": status == "pass",
        "status": status,
        "run": run.model_dump(mode="json"),
        "analysis_complete": run.required_analysis_complete,
        "analysis_errors": [error.detail for error in run.errors],
        "source_digest": run.source_sha256,
        "scope": {
            "requested": contract.scope,
            "exclusions": contract.exclude,
            "files_scanned": cov["files"],
            "files_skipped": len(cov["skipped"]),
        },
        "rev": rev,
        "violations": violations,
        "waived": waived,
        "notes": notes,
        "unused_allowances": sorted(f"{rule} -> {glob}" for rule, glob in owners.unused),
        "dynamic_sql": {
            "moved": [f"{x['from']} -> {x['file']}::{x['function']}" for x in moved],
            "unused": [f"{e[0]}::{e[1]}: {e[3]}" for e in sorted(unused_sql.elements())],
        },
        "coverage": cov,
        "limits": LIMITS,
    }


def _some(items: list[str], limit: int = 25) -> str:
    more: str = f" +{len(items) - limit} more" if len(items) > limit else ""
    return ", ".join(items[:limit]) + more


def _unresolved_lines(limitations: list[dict[str, Any]], per_rule: int) -> list[str]:
    """SQL the store rules did not check, so a pass is not read as covering it."""
    if not limitations:
        return []
    by_file: dict[str, set[int]] = {}
    for item in limitations:
        by_file.setdefault(item["file"], set()).add(item["line"])
    lines: list[str] = ["", "unresolved SQL sites (table access not fully checked):"]
    for file, numbers in sorted(by_file.items())[:per_rule]:
        shown: str = ",".join(str(n) for n in sorted(numbers)[:per_rule])
        more: str = f" +{len(numbers) - per_rule} more" if len(numbers) > per_rule else ""
        lines.append(f"  {file}:{shown}{more}")
    if len(by_file) > per_rule:
        lines.append(f"  ... +{len(by_file) - per_rule} more files (see --json)")
    return lines


def violation_lines(violations: list[dict[str, Any]], per_rule: int) -> list[str]:
    by_rule: dict[str, list[dict[str, Any]]] = {}
    for v in violations:
        by_rule.setdefault(v["rule"], []).append(v)
    lines: list[str] = []
    for rule, vs in by_rule.items():
        files: list[str] = sorted({v["file"] for v in vs})
        lines += ["", f"{rule}  ({len(vs)} in {len(files)} file(s))"]
        lines += [
            f"  {v['file']}:{v['line']}  {v['kind']}"
            + (f"  {v['where']}" if "where" in v else "")
            + (f"  {v['token']}" if rule == "dynamic_sql" else "")
            for v in vs[:per_rule]
        ]
        if len(vs) > per_rule:
            lines.append(f"  ... +{len(vs) - per_rule} more (see --json)")
    return lines


def _report(r: dict[str, Any], contract_path: str, per_rule: int) -> str:
    cov: dict[str, Any] = r["coverage"]
    lines: list[str] = [
        f"contract: {contract_path}",
        f"revision: {r['rev_sha']}",
        f"scanned:  {cov['files']} files ({cov['python']} python, {cov['text']} text); "
        f"skipped {len(cov['skipped'])} unsupported input; {len(cov['parse_errors'])} Python parse errors; "
        f"{len(cov['sql_limitations'])} unresolved SQL sites",
        "",
        (
            "REQUIRED ANALYSIS INCOMPLETE"
            if r["status"] == "incomplete"
            else "CONTRACT MET"
            if r["ok"]
            else f"CONTRACT NOT MET: {len(r['violations'])} violation(s)"
        )
        + f"; {len(r['waived'])} waived; {len(r['notes'])} docstring note(s)",
    ]
    lines += [f"  {error['stage']}: {error['detail']}" for error in r["run"]["errors"]]
    lines += _unresolved_lines(cov["sql_limitations"], per_rule)
    lines += violation_lines(r["violations"], per_rule)
    if r["waived"]:
        lines += ["", "waived:"]
        reasons: dict[tuple[str, str], int] = {}
        for w in r["waived"]:
            reasons[(w["rule"], w["reason"])] = reasons.get((w["rule"], w["reason"]), 0) + 1
        lines += [
            f"  {rule}: {n} occurrence(s) - {reason}"
            for (rule, reason), n in sorted(reasons.items())
        ]
    stale: list[str] = r["unused_allowances"] + [
        f"dynamic_sql -> {x}" for x in r["dynamic_sql"]["unused"]
    ]
    if not r["ok"]:
        lines += ["", CHANGE_HELP]
    if stale:
        lines += ["", "allowed but not used (remove when the code is gone for good):"]
        lines += [f"  {x}" for x in stale[:per_rule]]
        lines += [f"  ... +{len(stale) - per_rule} more (see --json)"] * (len(stale) > per_rule)
    lines += ["", "limits:"] + [f"  - {x}" for x in r["limits"]]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument(
        "--contract",
        required=True,
        help="packet .md with one ```arch-contract block, or a .yaml file",
    )
    ap.add_argument("--repo", default=".")
    ap.add_argument("--rev", default=None, help="git revision to check (default: working tree)")
    ap.add_argument("--json", default=None, help="write the full result as JSON here")
    ap.add_argument(
        "--sql-list",
        choices=["add", "prune"],
        help="update the contract's dynamic SQL list: add unlisted statements, or drop unused ones",
    )
    ap.add_argument("--per-rule", type=int, default=25, help="max occurrences printed per rule")
    args = ap.parse_args(argv)
    repo: Path = Path(args.repo).resolve()
    run = AuditRun()
    output: Path | None = Path(args.json) if args.json else None

    def publish(result: dict[str, Any]) -> None:
        if output is not None:
            atomic_json(output, result)

    try:
        if output and output.resolve() == Path(args.contract).resolve():
            raise ValueError("report and contract must use distinct paths")
        publish({"ok": False, "status": run.status, "run": run.model_dump(mode="json")})
        contract_path = Path(args.contract)
        contract_bytes: bytes = contract_path.read_bytes()
        contract: Contract = parse_contract(contract_path, contract_bytes)
        run.requested_scope = contract.scope
        revision: str | None = (
            (_git(repo, "rev-parse", "--verify", "--end-of-options", args.rev).decode().strip())
            if args.rev
            else None
        )
        generated: str | None = (
            output.resolve().relative_to(repo).as_posix()
            if revision is None and output and output.resolve().is_relative_to(repo)
            else None
        )
        if args.sql_list and not contract.dynamic_sql:
            raise ValueError("the contract declares no dynamic_sql list")
        sql_list: Path = contract_path.parent / (contract.dynamic_sql or "")
        listed: Counter[SqlSite] | None = (
            load_sql_baseline(sql_list.read_bytes()) if contract.dynamic_sql else None
        )
        if args.sql_list and listed is not None:
            found = check(contract, repo, revision, sql_baseline=listed)
            if found["status"] == "incomplete":
                raise ValueError(f"cannot update SQL list: {'; '.join(found['analysis_errors'])}")
            listed = relist(found["coverage"]["sql_limitations"], listed, args.sql_list)
            sql_list.write_text(dump_sql_baseline(listed), encoding="utf-8")
        r: dict[str, Any] = check(
            contract,
            repo,
            revision,
            run=run,
            generated_report=generated,
            sql_baseline=listed,
        )
        r["contract_sha256"] = hashlib.sha256(contract_bytes).hexdigest()
        r["rev"] = args.rev
        r["rev_sha"] = revision or "working tree"
        publish(r)
    except INPUT_ERRORS as e:
        run.fail(run.stage, str(e))
        if output and output.resolve() != Path(args.contract).resolve():
            try:
                publish({"ok": False, "status": run.status, "run": run.model_dump(mode="json")})
            except OSError as publish_error:
                print(f"contract report error: {publish_error}", file=sys.stderr)
        print(f"contract check error: {e}", file=sys.stderr)
        print(CHANGE_HELP, file=sys.stderr)
        return 2
    print(_report(r, args.contract, args.per_rule))
    return 0 if r["ok"] else 2 if r["status"] == "incomplete" else 1


if __name__ == "__main__":
    sys.exit(main())
