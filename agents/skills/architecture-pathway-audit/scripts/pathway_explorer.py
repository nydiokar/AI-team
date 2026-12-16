#!/usr/bin/env python3
"""Interactive execution-path explorer backed by Codebase Memory MCP (CBM) + a Python AST adapter.

* CBM is queried through ONE long-lived MCP stdio session (warm queries ~30 ms).
* Nodes are identified by CBM `qualified_name` (CBM 0.11 rejects `id()` in WHERE).
* API routes come from a generic FastAPI AST adapter (CBM misses nested handlers and
  include_router prefixes); handlers are linked to CBM symbols by file + definition line.
* Every expansion (node, direction) is cached on disk and invalidated per changed file.
* Structural findings are deterministic graph rules; no LLM decides what exists.
"""

from __future__ import annotations

import argparse
import ast
import builtins
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import threading
import time
import webbrowser
from collections import Counter, deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socket import socket
from typing import Any, cast
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cbm_client import CBMClient, CBMError, cypher_str, find_executable  # noqa: E402
from pyast_adapter import (  # noqa: E402
    call_sites,
    compose_routes,
    find_def,
    module_name,
    parse_file,
    resolve_module,
)
from run_result import AuditRun, RunError, atomic_json, atomic_text  # noqa: E402
from structure import FLOW, LOW_CONFIDENCE, analyze  # noqa: E402

SCHEMA: int = 10
OUT_RELS: str = "CALLS|ASYNC_CALLS|HTTP_CALLS|SPAWNS|CALL_REFERENCE|HANDLES|CONFIGURES|WRITES"
NODE_FIELDS: str = (
    "{v}.qualified_name AS q, labels({v}) AS l, {v}.name AS n, {v}.file_path AS f, "
    "{v}.start_line AS s, {v}.end_line AS e"
)
CODE_EXTS: frozenset[str] = frozenset(
    {
        ".py",
        ".pyi",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".sh",
        ".ps1",
        ".sql",
    }
)
SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "node_modules",
        ".next",
        "dist",
        "build",
        ".venv",
        "venv",
        "__pycache__",
        ".arch-audit",
        ".claude",
        ".cache",
        "coverage",
        ".pytest_cache",
        "target",
        ".codebase-memory",
    }
)
BUILTIN_TYPE_METHODS: frozenset[str] = frozenset(
    n
    for t in (dict, list, str, set, tuple, bytes, frozenset, int, float)
    for n in dir(t)
    if not n.startswith("_")
)
BUILTIN_NAMES: frozenset[str] = frozenset(dir(builtins))
SPAWN_KINDS: frozenset[str] = frozenset({"spawned_call", "spawn_ref"})
MAX_CANDIDATE_EDGES: int = 6
MAX_SOURCE_BYTES: int = 2_000_000
MAX_HTTP_CONCURRENCY: int = 4
MAX_QUERY_BYTES: int = 8192
EXPANSION_BUDGET_SECONDS: float = 20.0
HTTP_DEADLINE: ContextVar[float | None] = ContextVar("http_deadline", default=None)


class AuditStaleError(CBMError):
    """An analysis input changed while the run was active."""


def log(msg: str) -> None:
    print("[pathway]", msg, flush=True)


def _int(v: Any) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _labels(v: Any) -> list[str]:
    if isinstance(v, list):
        return [str(x) for x in v]
    try:
        parsed: Any = json.loads(v)
        return [str(x) for x in parsed] if isinstance(parsed, list) else [str(parsed)]
    except (TypeError, ValueError):
        return [str(v)] if v else []


def _props(v: Any) -> dict[str, Any]:
    if isinstance(v, dict):
        return v
    try:
        p: Any = json.loads(v) if v else {}
        return p if isinstance(p, dict) else {}
    except (TypeError, ValueError):
        return {}


def _low(props: dict[str, Any]) -> bool:
    """CBM marks name-guessed resolutions with low confidence (suffix_match 0.09/0.21 observed wrong)."""
    try:
        return float(props.get("confidence", 1)) < LOW_CONFIDENCE
    except (TypeError, ValueError):
        return False


def scan_files(scope: Path) -> dict[str, tuple[int, int]]:
    """rel -> (size, mtime_ns) for every code file under scope."""
    out: dict[str, tuple[int, int]] = {}

    def raise_walk_error(exc: OSError) -> None:
        raise exc

    for directory, dirs, files in os.walk(scope, onerror=raise_walk_error):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(files):
            p: Path = Path(directory) / name
            if p.suffix.lower() not in CODE_EXTS and name not in {".gitignore", ".cbmignore"}:
                continue
            st: os.stat_result = p.lstat()
            out[p.relative_to(scope).as_posix()] = (st.st_size, st.st_mtime_ns)
    return out


def sha256(p: Path) -> str:
    with p.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def render_snapshot(state: dict[str, Any]) -> str:
    template: str = Path(__file__).with_name("viewer.html").read_text(encoding="utf-8")
    payload: str = json.dumps(state, ensure_ascii=False).replace("<", "\\u003c")
    return template.replace("/*__INITIAL_STATE__*/null", payload)


def cbm_node(row: dict[str, Any]) -> dict[str, Any]:
    labels: list[str] = _labels(row.get("l"))
    kind: str = labels[-1] if labels else "Unknown"
    f: str = str(row.get("f") or "")
    qn: str = str(row.get("q") or "")
    if f.startswith("<") or qn.startswith("builtins."):
        kind = "External"
    if kind == "Route":  # CBM Route nodes reached via HTTP_CALLS are client-side URL targets
        m: re.Match[str] | None = re.match(r"__route__([A-Z]+)__(.*)", qn)
        label: str = f"{m.group(1)} {m.group(2)}" if m else qn
    else:
        label = str(row.get("n") or qn.rsplit(".", 1)[-1])
    if kind == "Module":
        label = f
    comp: str = qn.rsplit(".", 1)[0] if kind in ("Method", "Function", "Variable", "Class") else qn
    return {
        "id": qn,
        "kind": kind,
        "label": label,
        "qn": qn,
        "file": f if not f.startswith("<") else "",
        "line": _int(row.get("s")),
        "end_line": _int(row.get("e")),
        "component": comp,
        "source": "cbm",
    }


class Engine:
    """Holds the scoped graph cache and serves bounded on-demand expansions (shared by HTTP threads)."""

    def __init__(
        self,
        scope: Path,
        project: str,
        cache_dir: Path,
        out: Path,
        report: Path,
        cbm: CBMClient | None,
        page: int = 200,
        run: AuditRun | None = None,
        findings_offset: int = 0,
    ) -> None:
        self.scope: Path = scope.resolve()
        self.project: str = project
        self.dir: Path = cache_dir.resolve()
        self.dir.mkdir(parents=True, exist_ok=True)
        self.cache_path: Path = self.dir / "pathway_cache.json"
        self.out: Path = out
        self.report: Path = report
        self.cbm: CBMClient | None = cbm
        self.baseline_path: Path | None = None
        self.findings_offset: int = findings_offset
        self.page: int = page
        self.lock: threading.RLock = threading.RLock()
        self.ready: threading.Event = threading.Event()
        self.ready_error: str | None = None
        self.run: AuditRun = run or AuditRun(requested_scope=[str(self.scope)])
        self.sweep: dict[str, Any] | None = None
        self.sweep_entries: set[str] = set()
        self.skipped: dict[str, str] = {}
        self.cache_identity: dict[str, Any] = {
            "parser": platform.python_version(),
            "cbm_cache_dir": os.getenv("CBM_CACHE_DIR") or os.getenv("XDG_CACHE_HOME"),
            "tools": {
                name: sha256(Path(__file__).with_name(name))
                for name in (
                    "cbm_client.py",
                    "pathway_explorer.py",
                    "pyast_adapter.py",
                    "structure.py",
                )
            },
            "cbm_executable": sha256(Path(cbm.exe).resolve()) if cbm else None,
            "page_size": page,
        }
        self.cache_state: str = "missing"
        self.stats: dict[str, Any] = {
            "cache_hits": 0,
            "cache_misses": 0,
            "index_runs": 0,
            "index_seconds": 0.0,
            "expansions": 0,
            "last_expand_ms": None,
            "ast_reparsed_files": 0,
        }
        self.trees: dict[str, ast.Module] = {}
        self.nested_index: dict[str, list[dict[str, Any]]] | None = None
        self.version: int = 0
        self._findings_memo: tuple[int, dict[str, Any]] = (-1, {})
        self._medium_memo: (
            tuple[tuple[int, int], dict[str, dict[str, Any]], list[dict[str, Any]]] | None
        ) = None
        self.cache: dict[str, Any] = self._load()
        self.changed: set[str] = set()
        self.inventory: dict[str, Any] = {}

    # ------------------------------------------------------------------ cache
    def _load(self) -> dict[str, Any]:
        empty: dict[str, Any] = {
            "schema": SCHEMA,
            "identity": self.cache_identity,
            "project": self.project,
            "scope": str(self.scope),
            "files": {},
            "facts": {},
            "entries": {},
            "nodes": {},
            "symbols": None,
            "fanin": None,
            "cbm_routes": None,
            "index": None,
            "index_token": 0,
        }
        try:
            d: dict[str, Any] = json.loads(self.cache_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return empty
        except (OSError, ValueError):
            self.cache_state = "invalid"
            return empty
        if not isinstance(d, dict):
            self.cache_state = "invalid"
            return empty
        if (
            d.get("schema") != SCHEMA
            or d.get("project") != self.project
            or d.get("scope") != str(self.scope)
            or d.get("identity") != self.cache_identity
        ):
            self.cache_state = "identity_changed"
            return empty
        if any(
            key not in d or not isinstance(d[key], dict)
            for key in ("files", "facts", "entries", "nodes")
        ):
            self.cache_state = "invalid"
            return empty
        self.cache_state = "reused"
        return d

    def persist(self, *, verify_source: bool = False) -> None:
        st: dict[str, Any] = self.state()
        if verify_source and st["run"]["status"] in ("completed", "partial"):
            self.assert_generation_current()
        atomic_text(
            self.cache_path, json.dumps(self.cache, ensure_ascii=False, separators=(",", ":"))
        )
        atomic_text(self.out, self.render_html(st))
        atomic_json(
            self.report,
            {
                k: st[k]
                for k in (
                    "project",
                    "scope",
                    "run",
                    "coverage",
                    "analysis_scope",
                    "findings",
                    "stats",
                    "routes",
                )
            }
            | {
                "snapshot_path": str(self.out),
                "sql_edges": [
                    e for e in st["edges"] if e["type"] in ("READS_TABLE", "WRITES_TABLE")
                ],
            },
        )

    def render_html(self, st: dict[str, Any] | None = None) -> str:
        return render_snapshot(st or self.state())

    # ------------------------------------------------------- source tracking
    def source_blobs(self) -> Iterator[tuple[str, bytes | None, str | None]]:
        for rel, (size, _) in scan_files(self.scope).items():
            path: Path = self.scope / rel
            if path in (self.out, self.report, self.baseline_path) or path.is_relative_to(self.dir):
                continue
            if path.is_symlink() or not path.is_file():
                yield rel, None, "not a regular in-scope file"
                continue
            if size > MAX_SOURCE_BYTES:
                yield rel, None, f"exceeds {MAX_SOURCE_BYTES} bytes"
                continue
            with path.open("rb") as stream:
                data: bytes = stream.read(MAX_SOURCE_BYTES + 1)
            if len(data) > MAX_SOURCE_BYTES or b"\0" in data:
                yield rel, None, "binary or oversized source"
                continue
            yield rel, data, None

    def sync_files(self) -> set[str]:
        """Hash and parse the same bytes, retaining facts only for present sources."""
        old: dict[str, dict[str, Any]] = self.cache["files"]
        facts: dict[str, Any] = self.cache["facts"]
        changed: set[str] = set()
        new_files: dict[str, dict[str, Any]] = {}
        self.skipped = {}
        for rel, data, omission in self.source_blobs():
            if data is None:
                self.skipped[rel] = omission or "source unavailable"
                continue
            digest: str = hashlib.sha256(data).hexdigest()
            new_files[rel] = {"sha": digest}
            prior: dict[str, Any] = old.get(rel) or {}
            if prior.get("sha") != digest:
                changed.add(rel)
                self.trees.pop(rel, None)
            if rel.endswith((".py", ".pyi")) and (rel in changed or rel not in facts):
                try:
                    facts[rel] = parse_file(data.decode("utf-8-sig"), rel)
                except (SyntaxError, UnicodeDecodeError, ValueError) as exc:
                    facts[rel] = {
                        "module": module_name(rel),
                        "imports": {},
                        "defs": [],
                        "routers": {},
                        "routes": [],
                        "includes": [],
                        "returns": {},
                        "mounts": [],
                        "router_args": [],
                        "parse_error": f"{type(exc).__name__}: {exc}",
                    }
                self.stats["ast_reparsed_files"] += 1
        removed: set[str] = set(old) - set(new_files)
        for rel in removed:
            facts.pop(rel, None)
            self.trees.pop(rel, None)
        changed.update(removed)
        self.cache["files"] = new_files
        self.changed = changed
        self.inventory = compose_routes({r: f for r, f in facts.items()})
        if new_files:
            self.run.effective_scope = [str(self.scope)]
        identity = {rel: info["sha"] for rel, info in sorted(new_files.items())}
        self.run.source_sha256 = hashlib.sha256(
            json.dumps(identity, sort_keys=True).encode()
        ).hexdigest()
        return changed

    def assert_source_unchanged(self) -> None:
        paths: set[str] = set()
        skipped: dict[str, str] = {}
        for rel, data, omission in self.source_blobs():
            deadline: float | None = HTTP_DEADLINE.get()
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("Source freshness check exceeded the request deadline")
            if data is None:
                skipped[rel] = omission or "source unavailable"
                continue
            paths.add(rel)
            if self.cache["files"].get(rel, {}).get("sha") != hashlib.sha256(data).hexdigest():
                raise AuditStaleError(f"Source changed during analysis: {rel}")
        if paths != set(self.cache["files"]) or skipped != self.skipped:
            raise AuditStaleError("Source inventory changed during analysis")

    def assert_generation_current(self) -> None:
        self.assert_source_unchanged()
        if (
            self.cbm is not None
            and self.index_receipt(self.index_status()) != self.cache["index"]["receipt"]
        ):
            raise AuditStaleError("CBM index generation changed during analysis")

    def verify_live_state(self) -> None:
        if self.ready.is_set() and not self.ready_error and self.cbm is not None:
            self.assert_generation_current()

    def read_verified_source(self, rel: str) -> bytes:
        path: Path = (self.scope / rel).resolve()
        expected: str | None = self.cache["files"].get(rel, {}).get("sha")
        if not expected or not path.is_relative_to(self.scope) or not path.is_file():
            raise AuditStaleError(f"Source missing or unavailable since analysis: {rel}")
        with path.open("rb") as stream:
            blob: bytes = stream.read(MAX_SOURCE_BYTES + 1)
        if len(blob) > MAX_SOURCE_BYTES or hashlib.sha256(blob).hexdigest() != expected:
            raise AuditStaleError(f"Source changed since analysis: {rel}")
        return blob

    def invalidate(self, changed: set[str]) -> int:
        """Keep content-matched AST facts and discard adjacency from the previous source."""
        return self.reset_index_graph() if changed else 0

    def reset_index_graph(self) -> int:
        dropped: int = len(self.cache["entries"])
        self.cache.update(entries={}, nodes={}, symbols=None, fanin=None, cbm_routes=None)
        self.nested_index = None
        self.version += 1
        return dropped

    def ensure_index(self) -> None:
        """Background: (re)index the scoped CBM project only when needed, then mark ready."""
        try:
            if self.cbm is None:
                raise CBMError("CBM executable unavailable")
            self.run.stage = "index"
            self.cbm.ensure_started(init_timeout=self.cbm.timeout)
            index: dict[str, Any] = self.cache.get("index") or {}
            need: bool = bool(self.changed) or not index.get("receipt")
            if not need:
                try:
                    st: dict[str, Any] = self.index_status()
                    need = self.index_receipt(st) != index["receipt"]
                except CBMError:
                    need = True
            if need:
                t0: float = time.perf_counter()
                log(
                    f"Indexing ONLY {self.scope} into CBM project {self.index_project} "
                    f"({len(self.changed)} changed files)..."
                )
                res: Any = self.cbm.tool(
                    "index_repository",
                    {"repo_path": str(self.scope), "name": self.index_project},
                    timeout=1800,
                )
                dt: float = time.perf_counter() - t0
                if not isinstance(res, dict) or any(
                    not isinstance(res.get(k), int) or res[k] < 0 for k in ("nodes", "edges")
                ):
                    raise CBMError("index_repository returned incomplete index metadata")
                st = self.index_status()
                receipt: dict[str, Any] = self.index_receipt(st)
                with self.lock:
                    self.stats["index_runs"] += 1
                    self.stats["index_seconds"] += dt
                    self.cache["index"] = {
                        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                        "seconds": round(dt, 2),
                        "nodes": res["nodes"],
                        "edges": res["edges"],
                        "receipt": receipt,
                    }
                    self.cache["index_token"] = int(self.cache.get("index_token") or 0) + 1
                    self.reset_index_graph()
                log(
                    f"CBM index ready in {dt:.1f}s: {(res or {}).get('nodes')} nodes, {(res or {}).get('edges')} edges"
                )
            else:
                log("CBM index reused (no source changes since last run).")
            assert self.cache.get("index") is not None
            self.cache["index"]["coverage"] = {
                key: st.get(key)
                for key in ("parse_partial", "parse_unusable", "skipped", "not_indexed")
            }
            with self.lock:  # warm the global tables so the first click is not the slow one
                t1: float = time.perf_counter()
                self.run.stage = "graph inventory"
                self.symbols()
                self.fanin()
                self.cbm_routes()
                self.nested_callers()
                self.version += 1
                self.run.stage = "analysis"
                log(f"CBM statistics + nested-call index warmed in {time.perf_counter() - t1:.1f}s")
        except (
            CBMError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            subprocess.SubprocessError,
        ) as exc:
            self.ready_error = f"CBM unavailable: {exc}"
            self.run.fail(self.run.stage, self.ready_error)
            log("ERROR " + self.ready_error)
        finally:
            self.ready.set()

    def index_status(self) -> dict[str, Any]:
        cbm: CBMClient = self._need_cbm()
        args: dict[str, str] = {
            "project": self.index_project,
            "format": "json",
            "diagnostics": "summary",
        }
        deadline: float | None = HTTP_DEADLINE.get()
        response: Any = (
            cbm.tool("index_status", args, deadline=deadline)
            if deadline is not None
            else cbm.tool(
                "index_status",
                args,
            )
        )
        if not isinstance(response, dict):
            raise CBMError("CBM did not return an index status object")
        return response

    @property
    def index_project(self) -> str:
        """Key native indexes by source and binary. Logical graph IDs remain stable."""
        source_key = json.dumps(
            [
                self.project,
                str(self.scope),
                self.run.source_sha256,
                self.cache_identity["cbm_executable"],
                self.cache_identity["cbm_cache_dir"],
            ]
        ).encode()
        return "pathway-" + hashlib.sha256(source_key).hexdigest()[:48]

    def index_receipt(self, status: dict[str, Any]) -> dict[str, Any]:
        if (
            status.get("status") != "ready"
            or status.get("project") != self.index_project
            or status.get("root_path") != str(self.scope)
            or not status.get("indexed_at")
            or any(not isinstance(status.get(k), int) for k in ("nodes", "edges"))
        ):
            raise CBMError(
                "CBM index status could not attest the selected project, root and generation"
            )
        return {
            key: status[key] for key in ("project", "root_path", "indexed_at", "nodes", "edges")
        }

    def _need_cbm(self) -> CBMClient:
        if self.ready_error or self.cbm is None:
            raise CBMError(self.ready_error or "CBM disabled")
        return self.cbm

    def _q(self, cypher: str, page: int | None = None) -> tuple[list[dict[str, Any]], bool]:
        deadline: float | None = HTTP_DEADLINE.get()
        cbm: CBMClient = self._need_cbm()
        if deadline is None:
            return cbm.query(self.index_project, cypher, page or self.page)
        return cbm.query(self.index_project, cypher, page or self.page, deadline=deadline)

    def logical_qn(self, qn: str) -> str:
        prefix: str = self.index_project
        return self.project + qn[len(prefix) :] if qn.startswith(prefix + ".") else qn

    def indexed_qn(self, qn: str) -> str:
        return (
            self.index_project + qn[len(self.project) :]
            if qn.startswith(self.project + ".")
            else qn
        )

    def cbm_node(self, row: dict[str, Any]) -> dict[str, Any]:
        return cbm_node({**row, "q": self.logical_qn(str(row.get("q") or ""))})

    # ----------------------------------------------------- global CBM tables
    def symbols(self) -> dict[str, Any]:
        if self.cache.get("symbols") is None:
            rows, ok = self._q(
                "MATCH (n) WHERE n:Function OR n:Method OR n:Class OR n:Module RETURN "
                + NODE_FIELDS.format(v="n"),
                page=20000,
            )
            if not ok:
                raise CBMError("symbol table exceeded the paging cap")
            self.cache["symbols"] = [self.cbm_node(r) for r in rows]
        return self._symbol_index()

    def _symbol_index(self) -> dict[str, Any]:
        memo: Any = getattr(self, "_sym_memo", None)
        if memo and memo[0] is self.cache["symbols"]:
            return memo[1]
        by_qn: dict[str, dict[str, Any]] = {}
        by_line: dict[tuple[str, int], str] = {}
        by_name: dict[str, list[str]] = {}
        for n in self.cache["symbols"]:
            by_qn[n["qn"]] = n
            if n["kind"] == "External":
                continue
            if n["line"] is not None and n["kind"] != "Module":
                by_line[(n["file"], n["line"])] = n["qn"]
            if n["kind"] in ("Function", "Method"):
                by_name.setdefault(n["label"], []).append(n["qn"])
            if n["kind"] == "Module":
                by_line[(n["file"], 0)] = n["qn"]
        idx: dict[str, Any] = {"by_qn": by_qn, "by_line": by_line, "by_name": by_name}
        self._sym_memo = (self.cache["symbols"], idx)
        return idx

    def fanin(self) -> dict[str, int]:
        if self.cache.get("fanin") is None:
            rows, ok = self._q(
                "MATCH (a)-[r:CALLS]->(b) RETURN b.qualified_name AS q, count(r) AS c", page=20000
            )
            if not ok:
                raise CBMError("fan-in table exceeded the paging cap")
            self.cache["fanin"] = {self.logical_qn(r["q"]): _int(r["c"]) or 0 for r in rows}
        return self.cache["fanin"]

    def utility_threshold(self) -> int:
        vals: list[int] = sorted(
            v for k, v in (self.cache.get("fanin") or {}).items() if not k.startswith("builtins.")
        )
        return max(10, vals[int(len(vals) * 0.97)] if vals else 10)

    def orphan_roots(self) -> list[str]:
        """Public callables with no inbound CALLS edge: process/loop entry points and interface-dispatch targets."""
        fan: dict[str, int] = self.fanin()
        return sorted(
            n["qn"]
            for n in self.cache["symbols"]
            if n["kind"] in ("Function", "Method")
            and not n["label"].startswith("_")
            and n["qn"] not in fan
        )

    def cbm_routes(self) -> list[dict[str, Any]]:
        if self.cache.get("cbm_routes") is None:
            rows, routes_complete = self._q(
                "MATCH (r:Route) RETURN r.qualified_name AS q", page=20000
            )
            client, targets_complete = self._q(
                "MATCH (a)-[:HTTP_CALLS]->(r:Route) RETURN DISTINCT r.qualified_name AS q",
                page=20000,
            )
            if not routes_complete or not targets_complete:
                raise CBMError("route cross-check exceeded the paging cap")
            cs: set[str] = {r["q"] for r in client}
            self.cache["cbm_routes"] = [
                {"qn": self.logical_qn(r["q"]), "client_target": r["q"] in cs} for r in rows
            ]
        return self.cache["cbm_routes"]

    # ------------------------------------------------------------- AST nodes
    def _tree(self, rel: str) -> ast.Module | None:
        if rel not in self.cache["facts"]:
            return None
        if rel not in self.trees:
            try:
                self.trees[rel] = ast.parse(
                    self.read_verified_source(rel).decode("utf-8-sig"), filename=rel
                )
            except (SyntaxError, ValueError):
                return None
        return self.trees[rel]

    def _facts_by_module(self) -> dict[str, tuple[str, dict[str, Any]]]:
        return {f["module"]: (rel, f) for rel, f in self.cache["facts"].items()}

    def def_node(self, rel: str, d: dict[str, Any]) -> dict[str, Any]:
        """Graph node for an AST definition: the CBM symbol when CBM indexed it, else an AST node."""
        sym: dict[str, Any] = self.symbols()
        qn: str | None = None if d["nested"] else sym["by_line"].get((rel, d["line"]))
        if qn:
            n: dict[str, Any] = dict(sym["by_qn"][qn])
            n["async"] = d["async"]
            return n
        mod: str = self.cache["facts"][rel]["module"]
        parent_def: dict[str, Any] | None = next(
            (x for x in self.cache["facts"][rel]["defs"] if x["qual"] == d["parent"]), None
        )
        comp: str = self.def_node(rel, parent_def)["id"] if parent_def else f"{self.project}.{mod}"
        return {
            "id": f"ast::{mod}.{d['qual']}",
            "kind": "NestedFunction" if d["nested"] else "Function",
            "label": d["name"],
            "qn": f"{mod}.{d['qual']}",
            "file": rel,
            "line": d["line"],
            "end_line": d["end_line"],
            "async": d["async"],
            "component": comp,
            "source": "ast",
        }

    def module_node(self, rel: str) -> dict[str, Any]:
        sym: dict[str, Any] = self.symbols()
        qn: str | None = sym["by_line"].get((rel, 0))
        if qn:
            return dict(sym["by_qn"][qn])
        return {
            "id": f"ast::{module_name(rel)}",
            "kind": "Module",
            "label": rel,
            "qn": module_name(rel),
            "file": rel,
            "line": 1,
            "end_line": None,
            "component": module_name(rel),
            "source": "ast",
        }

    def scope_node(self, mod: str, qual: str) -> dict[str, Any] | None:
        bm: dict[str, tuple[str, dict[str, Any]]] = self._facts_by_module()
        if mod not in bm:
            return None
        rel, f = bm[mod]
        if not qual:
            return self.module_node(rel)
        d: dict[str, Any] | None = next((x for x in f["defs"] if x["qual"] == qual), None)
        return self.def_node(rel, d) if d else None

    def resolve_call(self, rel: str, scope: str, call: dict[str, Any]) -> dict[str, Any]:
        """Deterministically resolve one AST call site to a graph node, or classify why not."""
        if call["kind"] == "dynamic":
            return {"status": "dynamic"}
        facts: dict[str, Any] = self.cache["facts"][rel]
        bm: dict[str, tuple[str, dict[str, Any]]] = self._facts_by_module()
        sym: dict[str, Any] = self.symbols()
        text: str = call["text"]
        head, _, rest = text.partition(".")
        defs: dict[str, dict[str, Any]] = {d["qual"]: d for d in facts["defs"]}
        chain: list[str] = [scope]
        while chain[-1]:
            chain.append(chain[-1].rpartition(".")[0])
        if not rest:
            for s in chain:
                q: str = f"{s}.{head}" if s else head
                if q in defs:
                    return {
                        "status": "resolved",
                        "node": self.def_node(rel, defs[q]),
                        "strategy": "lexical_scope",
                    }
        if head in ("self", "cls") and rest and "." not in rest:
            cls: str | None = next(
                (s for s in chain if s in defs and defs[s]["kind"] == "class"), None
            )
            if cls and f"{cls}.{rest}" in defs:
                return {
                    "status": "resolved",
                    "node": self.def_node(rel, defs[f"{cls}.{rest}"]),
                    "strategy": "self_method",
                }
        target: str | None = facts["imports"].get(head)
        if target:
            hit: tuple[str, str] | None = resolve_module(
                f"{target}.{rest}" if rest else target, set(bm)
            )
            if hit:
                hrel, hf = bm[hit[0]]
                hd: dict[str, Any] | None = next(
                    (x for x in hf["defs"] if x["qual"] == hit[1]), None
                )
                if hd:
                    return {
                        "status": "resolved",
                        "node": self.def_node(hrel, hd),
                        "strategy": "import",
                    }
                if not hit[1]:
                    return {"status": "unresolved", "reason": "module object called"}
                attr_name: str = hit[1].split(".")[-1]
                if "." not in hit[1] and not any(x["name"] == attr_name for x in hf["defs"]):
                    return {
                        "status": "unresolved",
                        "reason": f"{hit[0]}.{hit[1]} is not a definition (variable/re-export)",
                    }
            else:
                return {"status": "external", "reason": f"imported from {target}"}
        if not rest:
            if head in BUILTIN_NAMES:
                return {"status": "builtin"}
            return {
                "status": "unresolved",
                "reason": "local/callback name not bound to a definition",
            }
        name: str = call["name"]
        cands: list[str] = sym["by_name"].get(name, [])
        # Receiver-name narrowing: `orchestrator.x()` -> the only candidate whose owning class name
        # contains the receiver identifier (TaskOrchestrator.x). Deterministic, labelled lower-confidence.
        recv: str = text.split(".")[-2].strip("_").replace("_", "").lower()
        owned: list[str] = [
            c
            for c in cands
            if len(recv) >= 4
            and sym["by_qn"][c]["kind"] == "Method"
            and recv in c.split(".")[-2].lower()
        ]
        if len(cands) > 1 and len(owned) == 1:
            return {
                "status": "resolved",
                "node": dict(sym["by_qn"][owned[0]]),
                "strategy": "receiver_name_match",
                "confidence": 0.6,
            }
        if name in BUILTIN_TYPE_METHODS:
            return {
                "status": "ambiguous_builtin_name",
                "reason": f".{name}() also exists on builtin types; receiver type unknown",
                "candidates": cands[:8],
            }
        if len(cands) == 1:
            return {
                "status": "resolved",
                "node": dict(sym["by_qn"][cands[0]]),
                "strategy": "unique_method_name",
            }
        if cands:
            return {
                "status": "ambiguous",
                "reason": f"{len(cands)} definitions named {name}",
                "candidates": cands[:8],
            }
        return {"status": "external", "reason": "no in-scope definition with this name"}

    def _ast_out(
        self,
        rel: str,
        scope: str,
        fn: ast.AST,
        src_id: str,
        cbm_lines: dict[int, list[dict[str, Any]]] | None,
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]], Counter[str]]:
        """Edges/unresolved for one def body; with cbm_lines, only calls CBM did not already resolve."""
        edges: list[dict[str, Any]] = []
        nodes: dict[str, dict[str, Any]] = {}
        unresolved: list[dict[str, Any]] = []
        counts: Counter[str] = Counter()
        for c in call_sites(fn):
            if cbm_lines is not None:
                same: list[dict[str, Any]] = cbm_lines.get(c["line"], [])
                hit: dict[str, Any] | None = next(
                    (
                        e
                        for e in same
                        if str((e.get("props") or {}).get("callee", "")).split(".")[-1] == c["name"]
                    ),
                    None,
                )
                if hit:
                    if c["awaited"]:
                        hit["props"]["awaited"] = True
                    if c["kind"] in SPAWN_KINDS:
                        hit["props"]["spawned"] = True
                    counts["cbm"] += 1
                    continue
            r: dict[str, Any] = self.resolve_call(rel, scope, c)
            counts[r["status"]] += 1
            if r["status"] == "resolved":
                tgt: dict[str, Any] = r["node"]
                nodes[tgt["id"]] = tgt
                etype: str = "SPAWNS" if c["kind"] in SPAWN_KINDS else "CALLS"
                edges.append(
                    {
                        "from": src_id,
                        "to": tgt["id"],
                        "type": etype,
                        "file": rel,
                        "line": c["line"],
                        "source": "ast",
                        "props": {
                            "callee": c["text"],
                            "strategy": r["strategy"],
                            "awaited": c["awaited"],
                            **({"confidence": r["confidence"]} if "confidence" in r else {}),
                        },
                    }
                )
            elif r["status"] in ("ambiguous", "ambiguous_builtin_name", "unresolved", "dynamic"):
                unresolved.append(
                    {
                        "line": c["line"],
                        "callee": c["text"],
                        "status": r["status"],
                        "reason": r.get("reason", ""),
                        "candidates": r.get("candidates", []),
                    }
                )
                if (
                    r["status"] == "ambiguous"
                    and len(r.get("candidates", [])) <= MAX_CANDIDATE_EDGES
                ):
                    # Possible targets stay navigable but are never treated as facts by the analyzer.
                    for cq in r["candidates"]:
                        cn: dict[str, Any] | None = self._symbol_index()["by_qn"].get(cq)
                        if cn:
                            nodes[cq] = dict(cn)
                            edges.append(
                                {
                                    "from": src_id,
                                    "to": cq,
                                    "type": "CANDIDATE_CALL",
                                    "file": rel,
                                    "line": c["line"],
                                    "source": "ast",
                                    "low_confidence": True,
                                    "props": {
                                        "callee": c["text"],
                                        "strategy": "same_name_candidate",
                                        "candidates": len(r["candidates"]),
                                    },
                                }
                            )
        return edges, nodes, unresolved, counts

    def nested_callers(self) -> dict[str, list[dict[str, Any]]]:
        """Reverse index target -> edges from nested defs (CBM has no edges out of nested bodies)."""
        if self.nested_index is None:
            idx: dict[str, list[dict[str, Any]]] = {}
            for rel, f in sorted(self.cache["facts"].items()):
                tree: ast.Module | None = None
                for d in f["defs"]:
                    if not d["nested"] or d["kind"] == "class":
                        continue
                    tree = tree or self._tree(rel)
                    fn: ast.AST | None = find_def(tree, d["line"]) if tree else None
                    if fn is None:
                        continue
                    src: dict[str, Any] = self.def_node(rel, d)
                    edges, _, _, _ = self._ast_out(rel, d["qual"], fn, src["id"], None)
                    for e in edges:
                        idx.setdefault(e["to"], []).append({**e, "_node": src})
            self.nested_index = idx
        return self.nested_index

    # ------------------------------------------------------------- expansion
    def route(self, rid: str) -> dict[str, Any] | None:
        return next((r for r in self.inventory.get("routes", []) if r["id"] == rid), None)

    def route_node(self, r: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": r["id"],
            "kind": "Route",
            "label": f"{r['method']} {r['path']}",
            "qn": r["cbm_route_qn"] or "",
            "file": r["file"],
            "line": r["line"],
            "end_line": r["line"],
            "component": r["app"] or "unmounted",
            "source": "ast",
            "status": r["status"],
        }

    def handler_node(self, r: dict[str, Any]) -> dict[str, Any] | None:
        h: dict[str, Any] | None = r.get("handler")
        if not h:
            return None
        d: dict[str, Any] | None = next(
            (x for x in self.cache["facts"][h["file"]]["defs"] if x["qual"] == h["qual"]), None
        )
        return self.def_node(h["file"], d) if d else None

    def _route_entry(self, rid: str, direction: str) -> dict[str, Any]:
        r: dict[str, Any] | None = self.route(rid)
        if not r:
            raise KeyError(f"unknown route {rid}")
        rn: dict[str, Any] = self.route_node(r)
        nodes: dict[str, dict[str, Any]] = {rid: rn}
        edges: list[dict[str, Any]] = []
        if direction == "out":
            h: dict[str, Any] | None = self.handler_node(r)
            if h:
                nodes[h["id"]] = h
                edges.append(
                    {
                        "from": rid,
                        "to": h["id"],
                        "type": "HANDLES",
                        "file": r["file"],
                        "line": r["line"],
                        "source": "ast",
                        "props": {"methods": r["methods"]},
                    }
                )
        else:
            reg: dict[str, Any] | None = self.scope_node(r["registrar_module"], r["registrar"])
            prev: dict[str, Any] | None = reg
            if reg:
                nodes[reg["id"]] = reg
                edges.append(
                    {
                        "from": reg["id"],
                        "to": rid,
                        "type": "REGISTERS",
                        "file": r["file"],
                        "line": r["line"],
                        "source": "ast",
                        "props": {"raw_path": r["raw_path"]},
                    }
                )
            for link in r["mount_chain"]:
                comp: dict[str, Any] | None = self.scope_node(
                    link["composer_module"], link["composer"]
                )
                if comp and prev and comp["id"] != prev["id"]:
                    nodes[comp["id"]] = comp
                    edges.append(
                        {
                            "from": comp["id"],
                            "to": prev["id"],
                            "type": "INCLUDES",
                            "file": link["file"],
                            "line": link["line"],
                            "source": "ast",
                            "props": {"prefix": link["prefix"], "via": link["via"]},
                        }
                    )
                prev = comp or prev
        return {"nodes": nodes, "edges": edges, "unresolved": [], "complete": True, "counts": {}}

    def _routes_for_handler(self, handler_id: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for r in self.inventory.get("routes", []):
            h: dict[str, Any] | None = r.get("handler")
            if h and (
                handler_id == f"ast::{h['module']}.{h['qual']}"
                or self.symbols()["by_line"].get((h["file"], h["line"])) == handler_id
            ):
                out.append(r)
        return out

    def _map_cbm_route(
        self,
        me: str,
        t: str,
        props: dict[str, Any],
        other: dict[str, Any],
        nodes: dict[str, dict[str, Any]],
        edges: list[dict[str, Any]],
        base: dict[str, Any],
    ) -> bool:
        """Re-target CBM Route edges onto AST routes (CBM merges routes of different apps)."""
        if other["kind"] != "Route" or t == "HTTP_CALLS":
            if other["kind"] == "Route":
                other["kind"] = "HttpEndpoint"
            return False
        if t == "HANDLES":
            rs: list[dict[str, Any]] = [
                r for r in self._routes_for_handler(me) if r["cbm_route_qn"] == other["qn"]
            ]
            for r in rs:
                nodes[r["id"]] = self.route_node(r)
                edges.append({**base, "from": r["id"], "to": me, "type": "HANDLES", "props": props})
            return bool(rs)
        if props.get("via") == "route_registration":
            rs = [
                r
                for r in self.inventory.get("routes", [])
                if r["cbm_route_qn"] == other["qn"]
                and (self.scope_node(r["registrar_module"], r["registrar"]) or {}).get("id") == me
            ]
            for r in rs:
                nodes[r["id"]] = self.route_node(r)
                edges.append(
                    {**base, "from": me, "to": r["id"], "type": "REGISTERS", "props": props}
                )
            return bool(rs)
        return False

    def _cbm_entry(self, qn: str, direction: str) -> dict[str, Any]:
        sym: dict[str, Any] = self.symbols()
        me: dict[str, Any] = (
            sym["by_qn"].get(qn) or self.cache["nodes"].get(qn) or {"id": qn, "qn": qn, "file": ""}
        )
        nodes: dict[str, dict[str, Any]] = {}
        edges: list[dict[str, Any]] = []
        complete: bool = True
        Q: str = cypher_str(self.indexed_qn(qn))
        if direction == "out":
            rows, ok = self._q(
                f"MATCH (a)-[r:{OUT_RELS}]->(b) WHERE a.qualified_name = {Q} RETURN type(r) AS t, "
                f"properties(r) AS p, " + NODE_FIELDS.format(v="b")
            )
            is_method: bool = me.get("kind") in ("Method", None)  # OVERRIDE links methods only
            impl, ok2 = (
                self._q(
                    f"MATCH (b)<-[r:OVERRIDE]-(a) WHERE b.qualified_name = {Q} RETURN "
                    + NODE_FIELDS.format(v="a")
                )
                if is_method
                else ([], True)
            )
            sim, ok3 = self._q(
                f"MATCH (a)-[r:SIMILAR_TO]-(b) WHERE a.qualified_name = {Q} RETURN properties(r) AS p, "
                + NODE_FIELDS.format(v="b")
            )
            complete = ok and ok2 and ok3
            for row in rows:
                b: dict[str, Any] = self.cbm_node(row)
                props: dict[str, Any] = _props(row.get("p"))
                base: dict[str, Any] = {
                    "file": me.get("file"),
                    "line": _int(props.get("line")),
                    "source": "cbm",
                }
                if self._map_cbm_route(qn, row["t"], props, b, nodes, edges, base):
                    continue
                nodes[b["id"]] = b
                edges.append(
                    {
                        **base,
                        "from": qn,
                        "to": b["id"],
                        "type": row["t"],
                        "props": props,
                        **({"low_confidence": True} if _low(props) else {}),
                    }
                )
            for row in impl:
                b = self.cbm_node(row)
                nodes[b["id"]] = b
                edges.append(
                    {
                        "from": qn,
                        "to": b["id"],
                        "type": "OVERRIDDEN_BY",
                        "file": b["file"],
                        "line": b["line"],
                        "source": "cbm",
                        "props": {"derived_from": "OVERRIDE (implementation -> base)"},
                    }
                )
            for row in sim:
                b = self.cbm_node(row)
                nodes[b["id"]] = b
                a, z = sorted([qn, b["id"]])
                edges.append(
                    {
                        "from": a,
                        "to": z,
                        "type": "SIMILAR_TO",
                        "file": None,
                        "line": None,
                        "source": "cbm",
                        "props": _props(row.get("p")),
                    }
                )
            unresolved: list[dict[str, Any]] = []
            counts: Counter[str] = Counter()
            rel: str = me.get("file") or ""
            tree: ast.Module | None = (
                self._tree(rel) if rel.endswith(".py") and me.get("line") else None
            )
            fn: ast.AST | None = find_def(tree, me["line"]) if tree else None
            if fn is not None:
                facts: dict[str, Any] = self.cache["facts"].get(rel, {})
                d: dict[str, Any] | None = next(
                    (x for x in facts.get("defs", []) if x["line"] == me["line"]), None
                )
                by_line: dict[int, list[dict[str, Any]]] = {}
                for e in edges:
                    if e["source"] == "cbm" and e["from"] == qn and e["line"] is not None:
                        by_line.setdefault(e["line"], []).append(e)
                e2, n2, unresolved, counts = self._ast_out(
                    rel, d["qual"] if d else "", fn, qn, by_line
                )
                nodes.update({k: v for k, v in n2.items() if k not in nodes})
                have: set[tuple[str, str]] = {(e["to"], e["type"]) for e in edges}
                edges += [e for e in e2 if (e["to"], e["type"]) not in have]
            return {
                "nodes": nodes,
                "edges": edges,
                "unresolved": unresolved,
                "complete": complete,
                "counts": dict(counts),
                "ast_checked": fn is not None,
            }
        # Anchor the pattern on the known node: `(a)-[r]->(b) WHERE b...` scans every edge in CBM 0.11
        # (~1.3 s); the reversed pattern returns identical rows in ~40 ms.
        rows, ok = self._q(
            f"MATCH (b)<-[r:{OUT_RELS}]-(a) WHERE b.qualified_name = {Q} RETURN type(r) AS t, "
            f"properties(r) AS p, " + NODE_FIELDS.format(v="a")
        )
        base_rows, ok2 = (
            self._q(
                f"MATCH (a)-[r:OVERRIDE]->(b) WHERE a.qualified_name = {Q} RETURN "
                + NODE_FIELDS.format(v="b")
            )
            if me.get("kind") in ("Method", None)
            else ([], True)
        )
        complete = ok and ok2
        for row in rows:
            a2: dict[str, Any] = self.cbm_node(row)
            props = _props(row.get("p"))
            nodes[a2["id"]] = a2
            edges.append(
                {
                    "from": a2["id"],
                    "to": qn,
                    "type": row["t"],
                    "file": a2["file"],
                    "line": _int(props.get("line")),
                    "source": "cbm",
                    "props": props,
                    **({"low_confidence": True} if _low(props) else {}),
                }
            )
        for row in base_rows:
            b = self.cbm_node(row)
            nodes[b["id"]] = b
            edges.append(
                {
                    "from": b["id"],
                    "to": qn,
                    "type": "OVERRIDDEN_BY",
                    "file": me.get("file"),
                    "line": me.get("line"),
                    "source": "cbm",
                    "props": {"derived_from": "OVERRIDE"},
                }
            )
        for e in self.nested_callers().get(qn, []):
            nodes[e["_node"]["id"]] = e["_node"]
            edges.append({k: v for k, v in e.items() if k != "_node"})
        for r in self._routes_for_handler(qn):
            nodes[r["id"]] = self.route_node(r)
            edges.append(
                {
                    "from": r["id"],
                    "to": qn,
                    "type": "HANDLES",
                    "file": r["file"],
                    "line": r["line"],
                    "source": "ast",
                    "props": {},
                }
            )
        return {
            "nodes": nodes,
            "edges": edges,
            "unresolved": [],
            "complete": complete,
            "counts": {},
        }

    def _ast_entry(self, nid: str, direction: str) -> dict[str, Any]:
        dotted_name: str = nid[len("ast::") :]
        bm: dict[str, tuple[str, dict[str, Any]]] = self._facts_by_module()
        hit: tuple[str, str] | None = resolve_module(dotted_name, set(bm))
        if not hit:
            raise KeyError(f"unknown AST node {nid}")
        rel, f = bm[hit[0]]
        d: dict[str, Any] | None = next((x for x in f["defs"] if x["qual"] == hit[1]), None)
        if not hit[1]:
            return {"nodes": {}, "edges": [], "unresolved": [], "complete": True, "counts": {}}
        if d is None:
            raise KeyError(f"AST definition not found: {nid}")
        me: dict[str, Any] = self.def_node(rel, d)
        if direction == "out":
            tree: ast.Module | None = self._tree(rel)
            fn: ast.AST | None = find_def(tree, d["line"]) if tree else None
            if fn is None:
                raise KeyError(f"cannot parse {rel}:{d['line']}")
            edges, nodes, unresolved, counts = self._ast_out(rel, d["qual"], fn, nid, None)
            return {
                "nodes": {nid: me, **nodes},
                "edges": edges,
                "unresolved": unresolved,
                "complete": True,
                "counts": dict(counts),
                "ast_checked": True,
            }
        nodes2: dict[str, dict[str, Any]] = {nid: me}
        edges2: list[dict[str, Any]] = []
        for e in self.nested_callers().get(nid, []):
            nodes2[e["_node"]["id"]] = e["_node"]
            edges2.append({k: v for k, v in e.items() if k != "_node"})
        for r in self._routes_for_handler(nid):
            nodes2[r["id"]] = self.route_node(r)
            edges2.append(
                {
                    "from": r["id"],
                    "to": nid,
                    "type": "HANDLES",
                    "file": r["file"],
                    "line": r["line"],
                    "source": "ast",
                    "props": {},
                }
            )
        return {"nodes": nodes2, "edges": edges2, "unresolved": [], "complete": True, "counts": {}}

    def expand(
        self, nid: str, direction: str = "out", force: bool = False
    ) -> tuple[dict[str, Any], bool]:
        """Return (entry, cache_hit). An error raises; it is never stored as an empty neighbourhood."""
        if direction not in ("out", "in"):
            raise ValueError("direction must be out|in")
        key: str = f"{direction}|{nid}"
        with self.lock:
            if (
                key in self.cache["entries"]
                and self.cache["entries"][key].get("complete")
                and not force
            ):
                self.stats["cache_hits"] += 1
                return self.cache["entries"][key], True
            t0: float = time.perf_counter()
            if nid.startswith("route::"):
                entry: dict[str, Any] = self._route_entry(nid, direction)
            elif nid.startswith("ast::"):
                entry = self._ast_entry(nid, direction)
            else:
                entry = self._cbm_entry(nid, direction)
            entry["files"] = sorted(
                {str(n.get("file")) for n in entry["nodes"].values() if n.get("file")}
                | {str(e.get("file")) for e in entry["edges"] if e.get("file")}
            )
            entry["nodes"] = list(entry["nodes"].values())
            self.cache["entries"][key] = entry
            for n in entry["nodes"]:
                self.cache["nodes"][n["id"]] = n
            self.stats["cache_misses"] += 1
            self.stats["expansions"] += 1
            self.stats["last_expand_ms"] = round((time.perf_counter() - t0) * 1000, 1)
            self.version += 1
            return entry, False

    def expand_bfs(
        self,
        nid: str,
        direction: str,
        depth: int,
        cap: int,
        candidates: bool = False,
        deadline: float | None = None,
        visited_entries: set[str] | None = None,
    ) -> dict[str, Any]:
        """Bounded BFS expansion; reports truncation explicitly. `candidates` also follows CANDIDATE_CALL
        edges (interactive exploration); sweeps leave it off so analysis input stays factual."""
        follow: frozenset[str] = (
            FLOW | {"REGISTERS", "INCLUDES"} | ({"CANDIDATE_CALL"} if candidates else frozenset())
        )
        seen: set[str] = {nid}
        q: deque[tuple[str, int]] = deque([(nid, 0)])
        hits = misses = 0
        truncated: bool = False
        incomplete: bool = False
        depth_limited: bool = False
        timed_out: bool = False
        while q:
            if deadline is not None and time.monotonic() >= deadline:
                timed_out = True
                break
            cur, d = q.popleft()
            entry, hit = self.expand(cur, direction)
            if visited_entries is not None:
                visited_entries.add(f"{direction}|{cur}")
            hits += hit
            misses += not hit
            incomplete |= not entry["complete"]
            kinds: dict[str, str] = {n["id"]: n["kind"] for n in entry["nodes"]}
            for e in entry["edges"]:
                nxt: str = e["to"] if direction == "out" else e["from"]
                if nxt == cur or nxt in seen or e["type"] not in follow:
                    continue
                if kinds.get(nxt) in ("External", "HttpEndpoint", "EnvVar", "Variable", "Class"):
                    continue
                if d >= depth:
                    depth_limited = True
                    continue
                if len(seen) >= cap:
                    truncated = True
                    break
                seen.add(nxt)
                q.append((nxt, d + 1))
        return {
            "visited": len(seen),
            "cache_hits": hits,
            "cbm_expansions": misses,
            "truncated": truncated,
            "incomplete_adjacency": incomplete,
            "depth_limited": depth_limited,
            "timed_out": timed_out,
        }

    def sweep_paths(self, depth: int, cap: int, roots: str) -> None:
        routes: list[str] = [r["id"] for r in self.inventory["routes"]]
        orphans: list[str] = self.orphan_roots() if roots == "all" else []
        self.sweep_entries.clear()
        self.version += 1
        self.sweep = {
            "root_selection": roots,
            "configured_depth": depth,
            "configured_node_cap": cap,
            "route_roots": len(routes),
            "non_http_roots": len(orphans),
            "expanded_roots": 0,
            "depth_limited_roots": 0,
            "node_limited_roots": 0,
            "incomplete_adjacency_roots": 0,
        }
        self.run.stage = "sweep"
        for nid in routes + orphans:
            res: dict[str, Any] = self.expand_bfs(
                nid, "out", depth, cap, visited_entries=self.sweep_entries
            )
            self.sweep["expanded_roots"] += 1
            self.sweep["depth_limited_roots"] += res["depth_limited"]
            self.sweep["node_limited_roots"] += res["truncated"]
            self.sweep["incomplete_adjacency_roots"] += res["incomplete_adjacency"]
        self.run.stage = "analysis"

    # ------------------------------------------------------------------ state
    def twin_facts(self) -> list[dict[str, Any]]:
        """Fingerprints of defs, keyed to graph node ids (needs the CBM symbol table for stable ids)."""
        if self.cache.get("symbols") is None:
            return []
        out: list[dict[str, Any]] = []
        for rel, f in sorted(self.cache["facts"].items()):
            for d in f["defs"]:
                if d.get("fp"):
                    n: dict[str, Any] = self.def_node(rel, d)
                    out.append(
                        {
                            "id": n["id"],
                            "name": d["name"],
                            "file": rel,
                            "line": d["line"],
                            "h": d["fp"]["h"],
                            "size": d["fp"]["size"],
                            "nparams": d["fp"]["nparams"],
                            "callees": d["fp"]["callees"],
                            "tables": sorted({a["table"] for a in d.get("access", [])}),
                        }
                    )
        return out

    def medium_graph(self) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
        """Shared-medium layer: Table nodes plus READS_TABLE/WRITES_TABLE edges from every def whose SQL text names
        a table (AST-derived, independent of CBM; needs the symbol table only to reuse CBM node ids)."""
        key: tuple[int, int] = (self.version, len(self.cache["facts"]))
        if self._medium_memo and self._medium_memo[0] == key:
            return self._medium_memo[1], self._medium_memo[2]
        nodes: dict[str, dict[str, Any]] = {}
        edges: list[dict[str, Any]] = []
        if self.cache.get("symbols") is not None:
            for rel, f in sorted(self.cache["facts"].items()):
                owners: list[tuple[dict[str, Any], list[dict[str, Any]]]] = [
                    (self.def_node(rel, d), d["access"]) for d in f["defs"] if d.get("access")
                ]
                if f.get("module_access"):
                    owners.append((self.module_node(rel), f["module_access"]))
                for fn, accesses in owners:
                    for a in accesses:
                        tid: str = f"table::{a['table']}"
                        nodes[fn["id"]] = fn
                        nodes[tid] = {
                            "id": tid,
                            "kind": "Table",
                            "label": a["table"],
                            "qn": tid,
                            "file": "",
                            "line": None,
                            "end_line": None,
                            "component": "tables",
                            "source": "ast",
                        }
                        edges.append(
                            {
                                "from": fn["id"],
                                "to": tid,
                                "type": "READS_TABLE" if a["mode"] == "read" else "WRITES_TABLE",
                                "file": rel,
                                "line": a["line"],
                                "source": "ast",
                                "props": {
                                    "op": a["op"],
                                    "window": a["window"],
                                    "declaration_lines": a["declaration_lines"],
                                    "dynamic": a["dynamic"],
                                },
                            }
                        )
        self._medium_memo = (key, nodes, edges)
        return nodes, edges

    def graph(
        self, entry_keys: set[str] | None = None
    ) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], list[str]]:
        entries: dict[str, Any] = self.cache["entries"]
        if entry_keys is None:
            nodes: dict[str, dict[str, Any]] = dict(self.cache["nodes"])
        else:
            entries = {k: entries[k] for k in sorted(entry_keys)}
            nodes = {n["id"]: n for entry in entries.values() for n in entry["nodes"]}
        for r in self.inventory.get("routes", []):
            nodes.setdefault(r["id"], self.route_node(r))
        edges: dict[tuple[Any, ...], dict[str, Any]] = {}
        for entry in entries.values():
            for e in entry["edges"]:
                edges.setdefault((e["from"], e["to"], e["type"]), e)
        mn, me = self.medium_graph()
        for k, v in mn.items():
            nodes.setdefault(k, v)
        for e in me:
            props: dict[str, Any] = e["props"]
            edges.setdefault(
                (e["from"], e["to"], e["type"], e["file"], e["line"], props["op"], props["window"]),
                e,
            )
        return nodes, list(edges.values()), [r["id"] for r in self.inventory.get("routes", [])]

    def twin_nodes(self) -> dict[str, dict[str, Any]]:
        return {
            t["id"]: self.cache["nodes"].get(t["id"])
            or self.symbols()["by_qn"].get(t["id"])
            or {
                "id": t["id"],
                "kind": "Function",
                "label": t["name"],
                "file": t["file"],
                "line": t["line"],
                "component": t["id"].rsplit(".", 1)[0],
                "source": "ast",
            }
            for t in self.twin_facts()
        }

    def read_baseline(self) -> dict[str, Any]:
        if not self.baseline_path or not self.baseline_path.exists():
            return {}
        value: Any = json.loads(self.baseline_path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or not isinstance(value.get("acknowledged"), list):
            raise ValueError("baseline must contain an acknowledged list")
        ack: dict[str, Any] = {}
        for item in value["acknowledged"]:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("id"), str)
                or item["id"] in ack
            ):
                raise ValueError("baseline entries must have unique string IDs")
            ack[item["id"]] = item
        return ack

    def apply_baseline(self, res: dict[str, Any], ack: dict[str, Any]) -> None:
        """Tag acknowledgements across the full result, including omitted evidence pages."""
        known: set[str] = set(res["matching_acknowledgements"])
        for f in res["findings"]:
            f["status"] = "known" if f["id"] in ack else "new"
            if f["id"] in ack:
                f["acknowledged"] = {k: ack[f["id"]].get(k) for k in ("reason", "owner", "at")}
        res["scope"]["baseline"] = {
            "file": str(self.baseline_path) if self.baseline_path else None,
            "known": len(known),
            "new": sum(res["scope"]["counts_by_kind"].values()) - len(known),
            "stale_ids": sorted(set(ack) - known),
        }

    def findings(self) -> dict[str, Any]:
        if self._findings_memo[0] == self.version:
            return self._findings_memo[1]
        nodes, edges, roots = self.graph(self.sweep_entries if self.sweep is not None else None)
        ext: set[str] = {k for k, n in nodes.items() if n["kind"] in ("External", "HttpEndpoint")}
        by_qn: dict[str, dict[str, Any]] = (
            self._symbol_index()["by_qn"] if self.cache.get("symbols") else {}
        )
        for n in nodes.values():
            if n["kind"] == "Variable":
                n["owner_kind"] = (by_qn.get(n["component"]) or {}).get("kind", "unknown")
        fan: dict[str, int] = self.cache.get("fanin") or {}
        nodes.update(self.twin_nodes())
        ack: dict[str, Any] = self.read_baseline()
        res: dict[str, Any] = analyze(
            nodes,
            [e for e in edges if e["to"] not in ext],
            roots,
            fan,
            self.utility_threshold(),
            self.twin_facts(),
            findings_offset=self.findings_offset,
            acknowledged=frozenset(ack),
        )
        self.apply_baseline(res, ack)
        self._findings_memo = (self.version, res)
        return res

    def coverage(
        self, nodes: dict[str, dict[str, Any]], edges: list[dict[str, Any]]
    ) -> dict[str, Any]:
        routes: list[dict[str, Any]] = self.inventory.get("routes", [])
        entries: dict[str, Any] = self.cache["entries"]
        if self.sweep is not None:
            entries = {key: entries[key] for key in sorted(self.sweep_entries)}
        unresolved: Counter[str] = Counter()
        for k, e in entries.items():
            for u in e.get("unresolved", []):
                unresolved[u["status"]] += 1
        handler_kinds: Counter[str] = Counter()
        for r in routes:
            h: dict[str, Any] | None = r.get("handler")
            if not h:
                handler_kinds["unresolved"] += 1
            elif h["nested"]:
                handler_kinds["nested_ast_only"] += 1
            else:
                handler_kinds[
                    "cbm_symbol"
                    if self.cache.get("symbols") is not None
                    and self._symbol_index()["by_line"].get((h["file"], h["line"]))
                    else "module_level"
                ] += 1
        cross: dict[str, Any] = {"available": self.cache.get("cbm_routes") is not None}
        if cross["available"]:
            cbm_set: dict[str, bool] = {
                r["qn"]: r["client_target"] for r in self.cache["cbm_routes"]
            }
            ast_set: set[str] = {
                r["cbm_route_qn"] for r in routes if r["cbm_route_qn"] and r["method"] != "WS"
            }
            cross.update(
                {
                    "cbm_route_nodes": len(cbm_set),
                    "ast_route_keys": len(ast_set),
                    "matched": len(ast_set & set(cbm_set)),
                    "ast_only": sorted(ast_set - set(cbm_set)),
                    "cbm_only_server": sorted(q for q in set(cbm_set) - ast_set if not cbm_set[q]),
                    "cbm_only_client_http_targets": sorted(
                        q for q in set(cbm_set) - ast_set if cbm_set[q]
                    ),
                }
            )
        parse_errors: list[str] = [
            f"{rel}: {f['parse_error']}"
            for rel, f in self.cache["facts"].items()
            if f.get("parse_error")
        ]
        native_files: set[str] = {n["file"] for n in self.cache.get("symbols") or () if n["file"]}
        required_python: set[str] = {
            rel for rel, facts in self.cache["facts"].items() if facts.get("defs")
        }
        return {
            "source_files": len(self.cache["files"]),
            "skipped_files": self.skipped,
            "unindexed_python": sorted(required_python - native_files)
            if self.cbm is not None
            else [],
            "cbm_index_coverage": (self.cache.get("index") or {}).get("coverage"),
            "sql_limitations": [
                {"file": rel, **limitation}
                for rel, facts in sorted(self.cache["facts"].items())
                for limitation in facts.get("sql_limitations", [])
            ],
            "excluded_directory_names": sorted(SKIP_DIRS),
            "source_extensions": sorted(CODE_EXTS),
            "sweep": self.sweep,
            "routes_discovered": len(routes),
            "routes_by_status": dict(Counter(r["status"] for r in routes)),
            "routes_conditional_registration": sum(
                1 for r in routes if r.get("conditional_registration")
            ),
            "routes_loaded_in_selector": len(routes),
            "routes_expanded": sum(1 for r in routes if f"out|{r['id']}" in entries),
            "handlers": dict(handler_kinds),
            "route_cross_check_vs_cbm": cross,
            "route_limitations": self.inventory.get("limitations", []),
            "apps": self.inventory.get("apps", []),
            "loaded_nodes": len(nodes),
            "loaded_edges": len(edges),
            "edge_sources": dict(Counter(e.get("source") for e in edges)),
            "edge_types": dict(Counter(e["type"] for e in edges)),
            "expanded_entries": len(entries),
            "incomplete_entries": sorted(
                k for k, e in entries.items() if not e.get("complete", True)
            ),
            "unresolved_calls": dict(unresolved),
            "parse_errors": parse_errors,
            "cbm_limitations": [
                "CBM 0.11 does not index nested function bodies; nested handlers are linked by the "
                "AST adapter (edge source=ast).",
                "CBM Route nodes are keyed by METHOD+path only and ignore include_router prefixes; "
                "the route inventory is AST-derived.",
                "Calls on objects of unknown type resolve only when the method name is unique in "
                "scope (strategy=unique_method_name); otherwise listed as ambiguous.",
            ],
            "complete_repository_audit": False,
        }

    def state(self) -> dict[str, Any]:
        with self.lock:
            nodes, edges, roots = self.graph()
            fr: dict[str, Any] = (
                self.findings()
                if self.ready.is_set()
                and not self.ready_error
                and self.run.status != "failed"
                and self.cache.get("fanin") is not None
                else {
                    "findings": [],
                    "scope": {
                        "note": "CBM statistics not loaded yet; analysis pending first expansion."
                    },
                }
            )
            if self.sweep is None:
                cov = self.coverage(nodes, edges)
            else:
                sweep_nodes, sweep_edges, _ = self.graph(self.sweep_entries)
                cov = self.coverage(sweep_nodes, sweep_edges)
            run: AuditRun = self.run.model_copy(deep=True)
            if self.ready_error and run.status != "failed":
                run.fail("index", self.ready_error)
            if self.ready.is_set() and run.status != "failed":
                for key in (
                    "parse_errors",
                    "incomplete_entries",
                    "skipped_files",
                    "unindexed_python",
                ):
                    if cov[key]:
                        run.errors.append(
                            RunError(
                                stage="coverage", detail=f"{len(cov[key])} {key.replace('_', ' ')}"
                            )
                        )
                native: dict[str, Any] = cov["cbm_index_coverage"] or {}
                for key in ("parse_partial", "parse_unusable", "skipped"):
                    count: Any = (
                        (native[key] or {}).get("count")
                        if isinstance(native.get(key), dict)
                        else None
                    )
                    if self.cbm is not None and (type(count) is not int or count != 0):
                        run.errors.append(
                            RunError(
                                stage="index coverage",
                                detail=f"CBM {key} count is {count!r}; expected zero",
                            )
                        )
                if self.sweep and self.sweep["incomplete_adjacency_roots"]:
                    run.errors.append(
                        RunError(
                            stage="sweep", detail="some root adjacency queries exceeded the row cap"
                        )
                    )
                if self.cache_state == "invalid":
                    run.errors.append(
                        RunError(
                            stage="cache",
                            detail="invalid cache discarded; rerun using the rebuilt cache",
                        )
                    )
                if run.errors:
                    run.status = "incomplete"
                elif (
                    not self.sweep
                    or self.sweep["depth_limited_roots"]
                    or self.sweep["node_limited_roots"]
                    or fr["scope"].get("depth_limited_roots")
                ):
                    run.status = "partial"
                else:
                    run.status = "completed"
            cbm_stats: dict[str, Any] = {
                "cbm_calls": self.cbm.calls if self.cbm else 0,
                "cbm_query_seconds": round(self.cbm.call_seconds, 2) if self.cbm else 0,
                "cbm_version": self.cbm.version if self.cbm else "",
            }
            unresolved: dict[str, list[dict[str, Any]]] = {
                k.split("|", 1)[1]: e["unresolved"]
                for k, e in self.cache["entries"].items()
                if k.startswith("out|") and e.get("unresolved")
            }
            return {
                "project": self.project,
                "scope": str(self.scope),
                "run": run.model_dump(mode="json"),
                "nodes": list(nodes.values()),
                "edges": edges,
                "routes": [
                    {
                        k: r[k]
                        for k in (
                            "id",
                            "method",
                            "path",
                            "app",
                            "status",
                            "handler_status",
                            "file",
                            "line",
                            "mount_chain",
                            "cbm_route_qn",
                            "handler",
                            "conditional_registration",
                        )
                    }
                    for r in self.inventory.get("routes", [])
                ],
                "expanded": sorted(self.cache["entries"]),
                "unresolved": unresolved,
                "findings": fr["findings"],
                "analysis_scope": fr["scope"],
                "coverage": cov,
                "stats": {
                    **self.stats,
                    **cbm_stats,
                    "index": self.cache.get("index"),
                    "cache": {
                        "schema": SCHEMA,
                        "identity": self.cache_identity,
                        "state": self.cache_state,
                    },
                },
                "ready": self.ready.is_set(),
                "ready_error": self.ready_error,
            }

    def delta(
        self, before_nodes: set[str], before_edges: set[tuple[str, str, str]]
    ) -> dict[str, Any]:
        st: dict[str, Any] = self.state()
        st["nodes"] = [n for n in st["nodes"] if n["id"] not in before_nodes]
        st["edges"] = [
            e for e in st["edges"] if (e["from"], e["to"], e["type"]) not in before_edges
        ]
        st["delta"] = True
        return st

    def source(self, nid: str) -> dict[str, Any]:
        n: dict[str, Any] | None = self.graph()[0].get(nid)
        if not n or not n.get("file"):
            raise KeyError("node has no source file")
        blob: bytes = self.read_verified_source(n["file"])
        lines: list[str] = blob.decode("utf-8-sig", errors="replace").splitlines()
        start: int = max(1, (n.get("line") or 1))
        end: int = min(len(lines), max(start, n.get("end_line") or start), start + 79)
        return {
            "file": n["file"],
            "abs": str(self.scope / n["file"]),
            "start": start,
            "end": end,
            "text": "\n".join(lines[start - 1 : end]),
        }

    def search(self, q: str) -> list[dict[str, Any]]:
        ql: str = q.lower()
        out: list[dict[str, Any]] = []
        for n in self.symbols()["by_qn"].values():
            if n["kind"] != "External" and (ql in n["label"].lower() or ql in n["qn"].lower()):
                out.append(n)
        out.sort(key=lambda n: (not n["label"].lower().startswith(ql), len(n["qn"])))
        return out[:40]


# ---------------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:
        pass

    def send(self, obj: Any, status: int = 200) -> None:
        b: bytes = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self) -> None:  # noqa: N802
        eng: Engine = cast(ExplorerServer, self.server).engine
        try:
            if len(self.path) > MAX_QUERY_BYTES:
                self.send({"error": "Request target exceeds limit", "kind": "invalid_request"}, 414)
                return
            u = urlparse(self.path)
            p: dict[str, list[str]] = parse_qs(u.query, max_num_fields=8, errors="strict")
            if any(len(values) != 1 for values in p.values()):
                raise ValueError("Repeated query parameters")
            arg: Callable[[str, str], str] = lambda k, d="": p.get(k, [d])[0]
            if u.path in ("/api/expand", "/api/search") and eng.ready_error:
                self.send({"error": eng.ready_error, "kind": "index_unavailable"}, 503)
                return
            if u.path == "/":
                with graph_request(eng):
                    eng.verify_live_state()
                    b: bytes = eng.render_html().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
            elif u.path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
            elif u.path == "/api/state":
                with graph_request(eng):
                    eng.verify_live_state()
                    state: dict[str, Any] = eng.state()
                self.send(state)
            elif u.path == "/api/expand":
                nid: str = arg("id")
                depth: int = int(arg("depth", "1"))
                dirs: list[str] = ["out", "in"] if arg("dir", "both") == "both" else [arg("dir")]
                if not nid or not 1 <= depth <= 6 or any(d not in ("out", "in") for d in dirs):
                    raise ValueError(
                        "Expansion requires an ID, depth 1..6 and direction in|out|both"
                    )
                with graph_request(eng) as deadline:
                    eng.verify_live_state()
                    nodes, edges, _ = eng.graph()
                    if nid not in nodes and nid not in eng.symbols()["by_qn"]:
                        raise KeyError("unknown node")
                    bn: set[str] = set(nodes)
                    be: set[tuple[str, str, str]] = {(e["from"], e["to"], e["type"]) for e in edges}
                    t0: float = time.perf_counter()
                    runs: list[dict[str, Any]] = [
                        eng.expand_bfs(
                            nid,
                            d,
                            depth if d == "out" else 1,
                            400,
                            candidates=True,
                            deadline=deadline,
                        )
                        for d in dirs
                    ]
                    if any(run["timed_out"] for run in runs):
                        raise TimeoutError("Expansion exceeded the request deadline")
                    eng.persist(verify_source=True)
                    res: dict[str, Any] = eng.delta(bn, be)
                res["request"] = {
                    "id": nid,
                    "dirs": dirs,
                    "depth": depth,
                    "runs": runs,
                    "ms": round((time.perf_counter() - t0) * 1000, 1),
                }
                self.send(res)
            elif u.path == "/api/source":
                with graph_request(eng):
                    result: dict[str, Any] = eng.source(arg("id"))
                self.send(result)
            elif u.path == "/api/search":
                q: str = arg("q")
                if not q or len(q) > 256:
                    raise ValueError("Search text must contain 1..256 characters")
                with graph_request(eng):
                    eng.verify_live_state()
                    matches: list[dict[str, Any]] = eng.search(q)
                self.send({"results": matches})
            else:
                self.send({"error": "Not found"}, 404)
        except KeyError as exc:
            self.send({"error": str(exc), "kind": "not_found"}, 404)
        except ValueError as exc:
            self.send({"error": str(exc), "kind": "invalid_request"}, 400)
        except (BrokenPipeError, ConnectionResetError):
            return
        except TimeoutError as exc:
            self.send({"error": str(exc), "kind": "timeout"}, 504)
        except AuditStaleError as exc:
            with eng.lock:
                eng.run.fail("freshness", str(exc))
                eng.ready_error = str(exc)
                eng.persist()
                failed_run = eng.run.model_dump(mode="json")
            self.send({"error": str(exc), "kind": "stale_input", "run": failed_run}, 409)
        except (CBMError, OSError) as exc:
            log(f"ERROR {self.path}: {exc}")
            self.send({"error": str(exc), "kind": "unavailable"}, 503)


@contextmanager
def graph_request(eng: Engine) -> Iterator[float]:
    deadline: float = time.monotonic() + EXPANSION_BUDGET_SECONDS
    if not eng.lock.acquire(timeout=2.0):
        raise TimeoutError("Explorer graph is busy")
    token = HTTP_DEADLINE.set(deadline)
    try:
        yield deadline
    finally:
        HTTP_DEADLINE.reset(token)
        eng.lock.release()


class ExplorerServer(ThreadingHTTPServer):
    """Admit a bounded number of loopback requests, including network writes."""

    daemon_threads = False
    request_queue_size = 128

    def __init__(self, port: int, engine: Engine) -> None:
        self.engine: Engine = engine
        self.slots: threading.BoundedSemaphore = threading.BoundedSemaphore(MAX_HTTP_CONCURRENCY)
        super().__init__(("127.0.0.1", port), Handler)

    def process_request(self, request: socket, client_address: tuple[str, int]) -> None:
        request.settimeout(10)
        if not self.slots.acquire(blocking=False):
            body: bytes = b'{"error":"Explorer is busy","kind":"overloaded"}'
            try:
                request.settimeout(0.1)
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n"
                    b"Content-Type: application/json\r\nContent-Length: "
                    + str(len(body)).encode()
                    + b"\r\n\r\n"
                    + body,
                )
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request: socket, client_address: tuple[str, int]) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Interactive execution-path explorer (CBM + FastAPI AST adapter)"
    )
    ap.add_argument("--repo", default=".")
    ap.add_argument(
        "--scope",
        default="src",
        help='Folder (relative to --repo) to index and analyse; "." for all',
    )
    ap.add_argument(
        "--project",
        required=True,
        help='CBM project base name; "-<scope>" is appended for sub-scopes',
    )
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--out", default=".arch-audit/pathways.html")
    ap.add_argument("--report", default=".arch-audit/findings.json")
    ap.add_argument("--cache-dir", default=None)
    ap.add_argument(
        "--cbm", default=None, help="Path to codebase-memory-mcp (default: PATH / %%LOCALAPPDATA%%)"
    )
    ap.add_argument(
        "--neighbors", type=int, default=200, help="CBM page size for adjacency queries"
    )
    ap.add_argument("--timeout", type=int, default=30, help="Per-query CBM timeout (seconds)")
    ap.add_argument(
        "--sweep-depth",
        type=int,
        default=0,
        help="Before serving, expand every route downstream N levels (cached) for repository-wide findings",
    )
    ap.add_argument(
        "--roots",
        choices=("routes", "all"),
        default="routes",
        help="Sweep roots: API routes only, or also every unreferenced public callable (non-HTTP entry points)",
    )
    ap.add_argument(
        "--sweep-cap", type=int, default=400, help="Max nodes visited per route during a sweep"
    )
    ap.add_argument(
        "--findings-offset",
        type=int,
        default=0,
        help="Skip this many findings per kind; use the previous report’s next_findings_offset",
    )
    ap.add_argument(
        "--baseline",
        default=".arch-audit/baseline.json",
        help='Committed acknowledgements: {"acknowledged": [{"id","reason","owner","at"}]}; matching findings show as known',
    )
    ap.add_argument(
        "--baseline-update",
        action="store_true",
        help="Acknowledge every current finding not yet in the baseline (reviewed-and-accepted snapshot), then exit",
    )
    ap.add_argument(
        "--refresh", action="store_true", help="Force CBM re-index and drop cached expansions"
    )
    ap.add_argument(
        "--refresh-routes",
        action="store_true",
        help="(compat) routes are always re-derived from changed files",
    )
    ap.add_argument(
        "--no-daemon",
        action="store_true",
        help="(compat, ignored) a single MCP session is always used",
    )
    ap.add_argument("--no-open", action="store_true")
    ap.add_argument("--no-serve", action="store_true", help="Write HTML/JSON and exit")
    a = ap.parse_args(argv)
    t_start: float = time.perf_counter()
    repo: Path = Path(a.repo).resolve()
    scope: Path = (repo / a.scope).resolve()
    report: Path = repo / a.report
    out: Path = repo / a.out
    baseline: Path = repo / a.baseline
    run = AuditRun(requested_scope=[a.scope])
    if len({report.resolve(), out.resolve(), baseline.resolve()}) != 3:
        ap.error("Report, snapshot and baseline must use distinct paths")
    cbm: CBMClient | None = None
    eng: Engine | None = None

    def publish_startup() -> None:
        from html import escape

        detail: str = run.errors[-1].detail if run.errors else "Analysis has not completed."
        atomic_json(
            report,
            {
                "project": a.project,
                "scope": str(scope),
                "run": run.model_dump(mode="json"),
                "coverage": {},
                "analysis_scope": {},
                "findings": [],
                "routes": [],
                "snapshot_path": str(out),
            },
        )
        atomic_text(
            out,
            f'<!doctype html><html lang="en"><meta charset="utf-8">'
            f"<title>Execution Path Explorer</title><h1>Analysis {run.status}</h1><p>{escape(detail)}</p>"
            f"<p>Run {run.id} · {run.started_at.isoformat()}</p></html>",
        )

    try:
        publish_startup()
        if not 1 <= a.neighbors <= 5000 or not 1 <= a.timeout <= 300:
            raise ValueError("--neighbors must be 1..5000 and --timeout must be 1..300")
        if a.sweep_depth < 0 or a.sweep_cap < 1 or a.findings_offset < 0:
            raise ValueError(
                "Sweep depth/offset must be nonnegative and sweep cap must be positive"
            )
        if not scope.is_dir() or not scope.is_relative_to(repo):
            raise ValueError("Scope must be an existing directory inside --repo")
        scope_id: str = scope.relative_to(repo).as_posix()
        project: str = (
            a.project
            if scope_id == "."
            else a.project
            + "-"
            + re.sub(
                r"[^A-Za-z0-9]+",
                "-",
                scope_id,
            ).strip("-")
        )
        project += "-" + hashlib.sha256(str(scope).encode()).hexdigest()[:16]
        ident: str = hashlib.sha256((str(scope) + "\n" + project).encode()).hexdigest()[:16]
        cache_dir: Path = (
            Path(a.cache_dir)
            if a.cache_dir
            else Path(os.getenv("LOCALAPPDATA") or Path.home() / ".cache")
            / "architecture-pathway-audit"
            / ident
        )
        log(f"Scope {scope} -> CBM project {project}; cache {cache_dir}")
        run.stage = "dependency"
        cbm = CBMClient(find_executable(a.cbm), timeout=a.timeout, log=log)
        eng = Engine(
            scope,
            project,
            cache_dir,
            out,
            report,
            cbm,
            page=a.neighbors,
            run=run,
            findings_offset=a.findings_offset,
        )
        if a.refresh:
            eng.cache.update({"entries": {}, "nodes": {}, "index": None})
            eng.cache_state = "refresh_requested"
        eng.baseline_path = baseline
        run.stage = "source inventory"
        changed: set[str] = eng.sync_files()
        if not eng.cache["files"]:
            raise ValueError("No supported source files in the requested scope")
        dropped: int = eng.invalidate(changed) if eng.cache.get("index") else 0
        log(
            f"Routes: {len(eng.inventory['routes'])} discovered via AST; {len(changed)} changed files; "
            f"{dropped} cached expansions invalidated; {len(eng.cache['entries'])} reused."
        )
        eng.ensure_index()
        if a.sweep_depth and not eng.ready_error:
            eng.sweep_paths(a.sweep_depth, a.sweep_cap, a.roots)
        st: dict[str, Any] = eng.state()
        eng.persist(verify_source=True)
        status: str = st["run"]["status"]
        log(
            f"{status}: wrote {eng.out} and {eng.report}; {len(st['findings'])} emitted findings; "
            f"{st['stats']['cbm_calls']} CBM calls; {time.perf_counter() - t_start:.1f}s"
        )
        for error in st["run"]["errors"]:
            log(f"{error['stage']}: {error['detail']}")
        if a.baseline_update:
            if status != "completed" or any(st["analysis_scope"]["omitted_by_kind"].values()):
                raise ValueError("A complete, unpaged sweep is required to update the baseline")
            old: dict[str, Any] = eng.read_baseline()
            stamp: str = time.strftime("%Y-%m-%d", time.gmtime())
            for item in st["findings"]:
                old.setdefault(
                    item["id"],
                    {
                        "id": item["id"],
                        "kind": item["kind"],
                        "anchor": item["anchor"],
                        "reason": "acknowledged by --baseline-update",
                        "owner": "",
                        "at": stamp,
                    },
                )
            atomic_json(baseline, {"acknowledged": list(old.values())})
            eng.version += 1
            eng.persist(verify_source=True)
            return 0
        if a.no_serve:
            if status != "completed":
                log(f"ANALYSIS NOT COMPLETE ({status})")
                return 2
            return 0
        serve(eng, a.port, a.no_open)
        return 2 if eng.state()["run"]["status"] in ("failed", "incomplete") else 0
    except KeyboardInterrupt:
        run.fail(run.stage, "Analysis interrupted")
        publish_startup()
        return 130
    except (CBMError, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        run.fail(run.stage, str(exc))
        print(f"ERROR [{run.stage}]: {exc}", file=sys.stderr)
        try:
            if eng is not None:
                eng.persist()
            else:
                publish_startup()
        except (OSError, ValueError, TypeError, KeyError) as publish_error:
            print(f"ERROR publishing full report: {publish_error}", file=sys.stderr)
            publish_startup()
        return 2
    finally:
        if cbm is not None:
            cbm.close()


def serve(eng: Engine, port: int, no_open: bool) -> None:
    url: str = f"http://127.0.0.1:{port}/"
    with ExplorerServer(port, eng) as server:
        log(f"Explorer {url} ready. Ctrl+C to stop.")
        if not no_open:
            webbrowser.open(url)
        try:
            server.serve_forever(poll_interval=0.3)
        except KeyboardInterrupt:
            pass
        finally:
            with eng.lock:
                eng.persist(verify_source=True)


if __name__ == "__main__":
    sys.exit(main())
