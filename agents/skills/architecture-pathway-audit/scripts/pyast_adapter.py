"""Generic Python AST adapter: FastAPI route discovery + per-function call sites.

Why it exists (verified on codebase-memory-mcp 0.11.0): CBM does not create nodes for
nested functions and drops their call edges, so handlers declared inside a router
factory (`def build_router(): router = APIRouter(); @router.get(...) def h(): ...`)
have no downstream graph at all. CBM also keys Route nodes only by METHOD+path, so
same-path routes of different apps collapse, and it does not apply `include_router`
prefixes. This module reconstructs the route inventory from source without any
project-specific names, and exposes call sites so nested bodies can be linked back
to CBM symbols.

Everything here is a pure function of file contents. Results are JSON-serialisable
dicts so they can be cached per file signature.
"""

from __future__ import annotations

import ast
import builtins
import copy
import hashlib
import re
from collections import Counter
from collections.abc import Iterable
from typing import Any, NamedTuple

HTTP_VERBS: frozenset[str] = frozenset(
    {"get", "post", "put", "patch", "delete", "options", "head", "trace"}
)
ROUTE_DECORATORS: frozenset[str] = HTTP_VERBS | {
    "api_route",
    "route",
    "websocket",
    "websocket_route",
}
ROUTER_CTORS: frozenset[str] = frozenset({"FastAPI", "APIRouter"})
BUILTIN_NAMES: frozenset[str] = frozenset(dir(builtins))
SPAWN_CALLEES: frozenset[str] = frozenset(
    {
        "create_task",
        "ensure_future",
        "run_in_executor",
        "to_thread",
        "submit",
        "Thread",
        "Process",
        "start_new_thread",
        "add_task",
        "call_soon",
        "call_soon_threadsafe",
        "run_coroutine_threadsafe",
        "gather",
    }
)


def module_name(rel: str) -> str:
    """'control/routes/sessions.py' -> 'control.routes.sessions' (CBM's convention)."""
    return re.sub(r"\.pyi?$", "", rel.replace("\\", "/")).replace("/", ".")


def norm_path(path: str) -> str:
    """Normalise path parameters the way CBM names Route nodes: '/a/{id}' -> '/a/{}'."""
    return re.sub(r"\{[^}]*\}", "{}", path)


def dotted(expr: ast.AST) -> str | None:
    """Return 'a.b.c' for Name/Attribute chains, None for anything dynamic."""
    parts: list[str] = []
    while isinstance(expr, ast.Attribute):
        parts.append(expr.attr)
        expr = expr.value
    if isinstance(expr, ast.Name):
        parts.append(expr.id)
        return ".".join(reversed(parts))
    return None


def _const_str(expr: ast.AST | None) -> str | None:
    return expr.value if isinstance(expr, ast.Constant) and isinstance(expr.value, str) else None


def _kw(call: ast.Call, name: str) -> ast.AST | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


def _methods(call: ast.Call, verb: str) -> list[str]:
    if verb in HTTP_VERBS:
        return [verb.upper()]
    if verb in ("websocket", "websocket_route"):
        return ["WS"]
    m: ast.AST | None = _kw(call, "methods")
    if isinstance(m, (ast.List, ast.Tuple, ast.Set)):
        vals: list[str] = [s.upper() for s in (_const_str(e) for e in m.elts) if s]
        if vals:
            return sorted(vals)
    return ["GET"] if m is None else ["<dynamic>"]


def _resolve_relative(module: str, is_pkg: bool, level: int, target: str | None) -> str:
    pkg: list[str] = module.split(".") if is_pkg else module.split(".")[:-1]
    if level > 1:
        pkg = pkg[: len(pkg) - (level - 1)]
    return ".".join([*pkg, *([target] if target else [])])


def parse_file(source: str, rel: str) -> dict[str, Any]:
    """Extract defs, imports, router instances, route registrations and include_router calls."""
    tree: ast.Module = ast.parse(source, filename=rel)
    mod: str = module_name(rel)
    is_pkg: bool = rel.replace("\\", "/").endswith("__init__.py")
    facts: dict[str, Any] = {
        "module": mod,
        "imports": {},
        "defs": [],
        "routers": {},
        "routes": [],
        "includes": [],
        "returns": {},
        "mounts": [],
        "router_args": [],
        "cond_returns": {},
        "sql_limitations": [],
    }
    bindings = sql_bindings(tree)
    sinks: frozenset[str] = sql_sink_aliases(tree)
    rebound: frozenset[str] = sql_rebound_names(tree)
    module_access, module_limits = sql_analysis(tree, bindings, sinks, rebound=rebound)
    facts["module_access"] = module_access
    facts["sql_limitations"].extend(_listed("<module>", v) for v in module_limits)
    router_vars: set[str] = {
        t.id
        for n in ast.walk(tree)
        if isinstance(n, ast.Assign)
        and isinstance(n.value, ast.Call)
        and (dotted(n.value.func) or "").split(".")[-1] in ROUTER_CTORS
        for t in n.targets
        if isinstance(t, ast.Name)
    }

    def on_def(node: ast.AST, scope: str, scope_kind: str, cond: bool) -> None:
        assert isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        qual: str = f"{scope}.{node.name}" if scope else node.name
        is_class: bool = isinstance(node, ast.ClassDef)
        facts["defs"].append(
            {
                "qual": qual,
                "name": node.name,
                "line": node.lineno,
                "end_line": getattr(node, "end_lineno", node.lineno),
                "async": isinstance(node, ast.AsyncFunctionDef),
                "kind": "class"
                if is_class
                else ("method" if scope_kind == "class" else "function"),
                "nested": scope_kind == "function",
                "parent": scope,
                "params": []
                if is_class
                else [
                    a.arg for a in [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
                ],
            }
        )
        acc, limitations = sql_analysis(node, bindings, sinks, rebound=rebound)
        if acc:
            facts["defs"][-1]["access"] = acc
        facts["sql_limitations"].extend(_listed(qual, v) for v in limitations)
        if not is_class:
            fp: dict[str, Any] | None = fingerprint(node)
            if fp:
                facts["defs"][-1]["fp"] = fp
        for dec in node.decorator_list:
            walk(dec, scope, scope_kind, cond)
            if (
                not is_class
                and isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Attribute)
                and dec.func.attr in ROUTE_DECORATORS
            ):
                p: ast.AST | None = dec.args[0] if dec.args else _kw(dec, "path")
                facts["routes"].append(
                    {
                        "router": dotted(dec.func.value),
                        "scope": scope,
                        "line": dec.lineno,
                        "path": _const_str(p),
                        "methods": _methods(dec, dec.func.attr),
                        "handler": qual,
                        "handler_ref": None,
                        "conditional": cond,
                    }
                )
        for child in node.body:
            walk(child, qual, "class" if is_class else "function", False)

    def bind(name: str, target: str, scope: str) -> None:
        # Module-level imports win; a function-local import only fills an unbound name.
        if scope == "" or name not in facts["imports"]:
            facts["imports"][name] = target

    def on_node(sub: ast.AST, scope: str, scope_kind: str, cond: bool) -> None:
        if isinstance(sub, ast.Import):
            for a in sub.names:
                bind(
                    a.asname or a.name.split(".")[0],
                    a.name if a.asname else a.name.split(".")[0],
                    scope,
                )
        elif isinstance(sub, ast.ImportFrom):
            base: str = (
                _resolve_relative(mod, is_pkg, sub.level, sub.module)
                if sub.level
                else (sub.module or "")
            )
            for a in sub.names:
                if a.name != "*":
                    bind(a.asname or a.name, f"{base}.{a.name}", scope)
        elif isinstance(sub, (ast.Assign, ast.AnnAssign)) and isinstance(sub.value, ast.Call):
            ctor: str | None = dotted(sub.value.func)
            targets: list[ast.AST] = (
                list(sub.targets) if isinstance(sub, ast.Assign) else [sub.target]
            )
            if ctor and ctor.split(".")[-1] in ROUTER_CTORS:
                pref: ast.AST | None = _kw(sub.value, "prefix")
                for t in targets:
                    if isinstance(t, ast.Name):
                        facts["routers"][f"{scope}:{t.id}"] = {
                            "kind": "app" if ctor.split(".")[-1] == "FastAPI" else "router",
                            "prefix": (_const_str(pref) or "") if pref is not None else "",
                            "dynamic_prefix": pref is not None and _const_str(pref) is None,
                            "line": sub.lineno,
                            "scope": scope,
                            "var": t.id,
                        }
        if isinstance(sub, ast.Call) and router_vars:
            # Calls that hand a router instance to another function (router passed as parameter).
            pos: list[str | None] = [a.id if isinstance(a, ast.Name) else None for a in sub.args]
            kws: dict[str, str] = {
                k.arg: k.value.id for k in sub.keywords if k.arg and isinstance(k.value, ast.Name)
            }
            if {*pos, *kws.values()} & router_vars:
                facts["router_args"].append(
                    {
                        "func": dotted(sub.func),
                        "scope": scope,
                        "line": sub.lineno,
                        "args": pos,
                        "kwargs": kws,
                    }
                )
        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
            recv: str | None = dotted(sub.func.value)
            attr: str = sub.func.attr
            if attr == "include_router" and sub.args:
                child: ast.AST = sub.args[0]
                desc: dict[str, Any] = (
                    {"kind": "call", "func": dotted(child.func)}
                    if isinstance(child, ast.Call)
                    else {"kind": "ref", "ref": dotted(child)}
                )
                pref2: ast.AST | None = _kw(sub, "prefix")
                facts["includes"].append(
                    {
                        "parent": recv,
                        "scope": scope,
                        "child": desc,
                        "line": sub.lineno,
                        "prefix": (_const_str(pref2) or "") if pref2 is not None else "",
                        "dynamic_prefix": pref2 is not None and _const_str(pref2) is None,
                    }
                )
            elif attr in ("add_api_route", "add_api_websocket_route") and sub.args:
                ep: ast.AST | None = sub.args[1] if len(sub.args) > 1 else _kw(sub, "endpoint")
                facts["routes"].append(
                    {
                        "router": recv,
                        "scope": scope,
                        "line": sub.lineno,
                        "path": _const_str(sub.args[0]),
                        "methods": ["WS"] if "websocket" in attr else _methods(sub, "api_route"),
                        "handler": None,
                        "handler_ref": dotted(ep) if ep is not None else None,
                        "conditional": cond,
                    }
                )
            elif attr == "mount" and sub.args:
                facts["mounts"].append(
                    {
                        "parent": recv,
                        "scope": scope,
                        "line": sub.lineno,
                        "path": _const_str(sub.args[0]),
                    }
                )
        elif isinstance(sub, ast.Return) and scope_kind == "function":
            if isinstance(sub.value, ast.Name):
                facts["returns"].setdefault(scope, []).append(sub.value.id)
            if cond:  # an early exit: registrations after it may not run
                facts["cond_returns"][scope] = min(
                    sub.lineno, facts["cond_returns"].get(scope, sub.lineno)
                )

    branchy: tuple[type, ...] = (
        ast.If,
        ast.Try,
        ast.For,
        ast.AsyncFor,
        ast.While,
        ast.Match,
        ast.IfExp,
    )

    def walk(node: ast.AST, scope: str, scope_kind: str, cond: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            on_def(node, scope, scope_kind, cond)
            return
        on_node(node, scope, scope_kind, cond)
        inner: bool = cond or isinstance(node, branchy)
        for child in ast.iter_child_nodes(node):
            walk(child, scope, scope_kind, inner)

    for top in tree.body:
        walk(top, "", "module", False)
    return facts


# ---------------------------------------------------------------------------
# Composition: resolve routers, include_router chains and full paths.
# ---------------------------------------------------------------------------
def resolve_module(name: str, modules: set[str]) -> tuple[str, str] | None:
    """Split an absolute dotted import into (scoped module, remaining attribute path).

    Imports may carry a prefix outside the indexed scope (e.g. 'src.' when indexing src/),
    so leading components are dropped until a scoped module matches.
    """
    parts: list[str] = name.split(".")
    for start in range(len(parts)):
        for end in range(len(parts), start, -1):
            cand: str = ".".join(parts[start:end])
            if cand in modules or cand + ".__init__" in modules:
                return (cand if cand in modules else cand + ".__init__"), ".".join(parts[end:])
    return None


def _scope_chain(scope: str) -> list[str]:
    chain: list[str] = [scope]
    while scope:
        scope = scope.rpartition(".")[0]
        chain.append(scope)
    return chain


def compose_routes(files: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Build the full route inventory from per-file facts ({rel: facts})."""
    by_mod: dict[str, tuple[str, dict[str, Any]]] = {
        f["module"]: (rel, f) for rel, f in files.items()
    }
    modules: set[str] = set(by_mod)

    def router_in(mod: str, scope: str, name: str) -> tuple[str, str] | None:
        _, f = by_mod[mod]
        for s in _scope_chain(scope):
            if f"{s}:{name}" in f["routers"]:
                return mod, f"{s}:{name}"
        return None

    def resolve_ref(mod: str, scope: str, ref: str | None) -> tuple[str, str] | None:
        """Resolve a dotted expression to a router instance (module, 'scope:var')."""
        if not ref:
            return None
        head, _, rest = ref.partition(".")
        if not rest:
            local: tuple[str, str] | None = router_in(mod, scope, head)
            if local:
                return local
        target: str | None = by_mod[mod][1]["imports"].get(head)
        if target:
            hit: tuple[str, str] | None = resolve_module(
                f"{target}.{rest}" if rest else target, modules
            )
            if hit and hit[1] and "." not in hit[1]:
                return router_in(hit[0], "", hit[1])
        return None

    def resolve_func(mod: str, scope: str, ref: str | None) -> tuple[str, str] | None:
        """Resolve a dotted callable to (module, def qual)."""
        if not ref:
            return None
        f: dict[str, Any] = by_mod[mod][1]
        quals: set[str] = {d["qual"] for d in f["defs"]}
        head, _, rest = ref.partition(".")
        if not rest:
            for s in _scope_chain(scope):
                q: str = f"{s}.{head}" if s else head
                if q in quals:
                    return mod, q
        target: str | None = f["imports"].get(head)
        if target:
            hit: tuple[str, str] | None = resolve_module(
                f"{target}.{rest}" if rest else target, modules
            )
            if hit and hit[1] and hit[1] in {d["qual"] for d in by_mod[hit[0]][1]["defs"]}:
                return hit
        return None

    # Parent -> child router links.
    links: list[dict[str, Any]] = []
    limitations: list[dict[str, Any]] = []
    for mod, (rel, f) in sorted(by_mod.items()):
        for inc in f["includes"]:
            parent: tuple[str, str] | None = resolve_ref(mod, inc["scope"], inc["parent"])
            child: tuple[str, str] | None = None
            if inc["child"]["kind"] == "ref":
                child = resolve_ref(mod, inc["scope"], inc["child"]["ref"])
            else:
                fn: tuple[str, str] | None = resolve_func(mod, inc["scope"], inc["child"]["func"])
                if fn:
                    returned: list[str] = by_mod[fn[0]][1]["returns"].get(fn[1], [])
                    child = next(
                        (r for r in (router_in(fn[0], fn[1], v) for v in returned) if r), None
                    )
            if parent and child:
                links.append(
                    {
                        "parent": parent,
                        "child": child,
                        "prefix": inc["prefix"] or "",
                        "file": rel,
                        "line": inc["line"],
                        "composer": inc["scope"],
                        "composer_mod": mod,
                    }
                )
            else:
                limitations.append(
                    {
                        "kind": "include_router_unresolved",
                        "file": rel,
                        "line": inc["line"],
                        "detail": f"parent={inc['parent']} child={inc['child']}",
                    }
                )
            if inc["dynamic_prefix"]:
                limitations.append(
                    {
                        "kind": "dynamic_prefix",
                        "file": rel,
                        "line": inc["line"],
                        "detail": "include_router prefix is not a string literal",
                    }
                )
        for m in f["mounts"]:
            limitations.append(
                {
                    "kind": "mounted_subapp",
                    "file": rel,
                    "line": m["line"],
                    "detail": f"mount({m['path']!r}) routes are not enumerated (static files or sub-app)",
                }
            )

    parents: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for ln in links:
        parents.setdefault(ln["child"], []).append(ln)

    def mount_chains(
        rkey: tuple[str, str], seen: frozenset[tuple[str, str]]
    ) -> list[tuple[tuple[str, str], str, list[dict[str, Any]]]]:
        """All (root app, accumulated prefix, include links) chains above a router."""
        info: dict[str, Any] = by_mod[rkey[0]][1]["routers"][rkey[1]]
        own: str = info["prefix"] or ""
        if info["kind"] == "app":
            return [(rkey, own, [])]
        out: list[tuple[tuple[str, str], str, list[dict[str, Any]]]] = []
        for ln in parents.get(rkey, []):
            if ln["parent"] in seen:
                limitations.append(
                    {
                        "kind": "router_cycle",
                        "file": ln["file"],
                        "line": ln["line"],
                        "detail": str(rkey),
                    }
                )
                continue
            for app, pre, chain in mount_chains(ln["parent"], seen | {rkey}):
                out.append((app, pre + ln["prefix"] + own, chain + [ln]))
        return out

    def receivers(
        mod: str, scope: str, ref: str | None
    ) -> list[tuple[tuple[str, str], dict[str, Any] | None]]:
        """Router instances a registration receiver can denote, incl. a router passed as a parameter."""
        direct: tuple[str, str] | None = resolve_ref(mod, scope, ref)
        if direct:
            return [(direct, None)]
        fdef: dict[str, Any] | None = next(
            (d for d in by_mod[mod][1]["defs"] if d["qual"] == scope), None
        )
        if not ref or "." in ref or not fdef or ref not in fdef["params"]:
            return []
        params: list[str] = fdef["params"][1:] if fdef["kind"] == "method" else fdef["params"]
        found: list[tuple[tuple[str, str], dict[str, Any] | None]] = []
        for cmod, (crel, cf) in sorted(by_mod.items()):
            for call in cf["router_args"]:
                if resolve_func(cmod, call["scope"], call["func"]) != (mod, scope):
                    continue
                arg: str | None = call["kwargs"].get(ref)
                if arg is None and ref in params and params.index(ref) < len(call["args"]):
                    arg = call["args"][params.index(ref)]
                hit: tuple[str, str] | None = resolve_ref(cmod, call["scope"], arg)
                if hit:
                    found.append(
                        (
                            hit,
                            {
                                "file": crel,
                                "line": call["line"],
                                "prefix": "",
                                "composer": call["scope"],
                                "composer_mod": cmod,
                                "via": f"parameter {ref}",
                            },
                        )
                    )
        return found

    routes: list[dict[str, Any]] = []
    for mod, (rel, f) in sorted(by_mod.items()):
        defs: dict[str, dict[str, Any]] = {d["qual"]: d for d in f["defs"]}
        for r in f["routes"]:
            handler_qual: str | None = r["handler"]
            handler_mod: str = mod
            if handler_qual is None and r["handler_ref"]:
                fn2: tuple[str, str] | None = resolve_func(mod, r["scope"], r["handler_ref"])
                if fn2:
                    handler_mod, handler_qual = fn2
            hrel: str = by_mod[handler_mod][0]
            hdef: dict[str, Any] | None = (
                defs
                if handler_mod == mod
                else {d["qual"]: d for d in by_mod[handler_mod][1]["defs"]}
            ).get(handler_qual or "")
            early: int | None = f.get("cond_returns", {}).get(r["scope"])
            base: dict[str, Any] = {
                "conditional_registration": bool(r.get("conditional"))
                or (early is not None and early < r["line"]),
                "methods": r["methods"],
                "raw_path": r["path"],
                "file": rel,
                "line": r["line"],
                "registrar": r["scope"],
                "registrar_module": mod,
                "handler": (
                    {
                        "module": handler_mod,
                        "file": hrel,
                        "qual": handler_qual,
                        "line": hdef["line"],
                        "end_line": hdef["end_line"],
                        "async": hdef["async"],
                        "nested": hdef["nested"],
                    }
                    if hdef
                    else None
                ),
            }
            recvs = receivers(mod, r["scope"], r["router"])
            variants: list[
                tuple[
                    tuple[str, str] | None, tuple[str, str] | None, str, list[dict[str, Any]], str
                ]
            ] = []
            for rkey, via in recvs:
                chains = mount_chains(rkey, frozenset())
                for app, pre, chain in chains:
                    variants.append((rkey, app, pre, ([via] if via else []) + chain, "registered"))
                if not chains:
                    variants.append((rkey, None, "", [via] if via else [], "router_not_mounted"))
            if not variants:
                variants.append((None, None, "", [], "receiver_unresolved"))
            for rkey, app, pre, chain, status in variants:
                if r["path"] is None:
                    status = "dynamic_path"
                full: str | None = (
                    (pre + r["path"]) if (r["path"] is not None and app) else r["path"]
                )
                app_id: str = f"{by_mod[app[0]][0]}:{app[1]}" if app else ""
                rrel: str = by_mod[rkey[0]][0] if rkey else ""
                for meth in r["methods"]:
                    routes.append(
                        {
                            **base,
                            "id": f"route::{app_id}::{meth} {full}",
                            "method": meth,
                            "path": full,
                            "app": app_id,
                            "router": f"{rrel}:{rkey[1]}" if rkey else None,
                            "status": status,
                            "handler_status": "resolved" if hdef else "unresolved",
                            "mount_chain": [
                                {
                                    "file": c["file"],
                                    "line": c["line"],
                                    "prefix": c["prefix"],
                                    "composer": c["composer"],
                                    "composer_module": c["composer_mod"],
                                    "via": c.get("via", "include_router"),
                                }
                                for c in chain
                            ],
                            "cbm_route_qn": f"__route__{meth}__{norm_path(full)}" if full else None,
                        }
                    )
    for r2 in routes:
        if r2["conditional_registration"]:
            limitations.append(
                {
                    "kind": "conditional_registration",
                    "file": r2["file"],
                    "line": r2["line"],
                    "detail": f"{r2['method']} {r2['path']} is registered under a branch or after a "
                    f"conditional early return; it may be absent at runtime",
                }
            )
    routes.sort(key=lambda x: (x["app"], x["path"] or "", x["method"]))
    seen_ids: dict[str, int] = {}
    for r in routes:  # make ids unique if two handlers register the same method+path
        n: int = seen_ids.get(r["id"], 0)
        seen_ids[r["id"]] = n + 1
        if n:
            r["id"] += f"#{n + 1}"
            r["duplicate_registration"] = True
    return {
        "routes": routes,
        "limitations": limitations,
        "apps": sorted({r["app"] for r in routes if r["app"]}),
    }


# ---------------------------------------------------------------------------
# Call sites inside one function body (used for nested defs CBM did not index and to
# annotate CBM edges with await/spawn facts).
# ---------------------------------------------------------------------------
def find_def(tree: ast.Module, line: int) -> ast.AST | None:
    for node in walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.lineno == line
        ):
            return node
    return None


_SQL_STMT: re.Pattern[str] = re.compile(r"\b(SELECT|INSERT|UPDATE|DELETE|REPLACE)\b", re.I)
_SQL_TOKENS: re.Pattern[str] = re.compile(
    r"--[^\n]*|/\*.*?(?:\*/|$)|'(?:(?:'')|[^'])*'|"
    r'"(?:""|[^"])*"|`(?:``|[^`])*`|\[[^\]]*\]|'
    r"[\w$]*\x00[\w$]*|[\w$]+|[^\s]",
    re.S,
)
_SQL_IDENTIFIER: re.Pattern[str] = re.compile(r"[a-z_\u0080-\uffff][\w$]*\Z", re.I)
_SQL_SINKS: frozenset[str] = frozenset({"execute", "executemany", "executescript"})
_SQL_DML: frozenset[str] = frozenset({"select", "insert", "update", "delete", "replace", "values"})
_SQL_CLAUSES: frozenset[str] = frozenset(
    {
        "where",
        "group",
        "having",
        "order",
        "limit",
        "window",
        "union",
        "intersect",
        "except",
        "returning",
    }
)
_SQL_RESERVED: frozenset[str] = _SQL_DML | _SQL_CLAUSES | {"from", "join", "into", "set"}
# Statements that name no table. ATTACH, VACUUM INTO and DDL are not among them.
_SQL_CONTROL: frozenset[str] = frozenset(
    {"begin", "commit", "end", "rollback", "savepoint", "release", "pragma", "analyze", "reindex"}
)
_SQL_DYNAMIC: str = "\x00"
_SQL_PRAGMA: re.Pattern[str] = re.compile(r"\s*PRAGMA\s", re.I)
_PLACEHOLDER: re.Pattern[str] = re.compile(r"[\s(]*\?[\s?,)]*")
SQL_ATTACH: str = "ATTACH opens another database"
MAX_SITE_CHARS: int = 160


def child_nodes(node: ast.AST) -> tuple[ast.AST, ...]:
    """``ast.iter_child_nodes``, remembered on the node. Only for trees nobody changes: every
    rule walks the same tree again, and finding the children is most of that work."""
    known: tuple[ast.AST, ...] | None = node.__dict__.get("_child_nodes")
    if known is None:
        known = tuple(ast.iter_child_nodes(node))
        node._child_nodes = known  # type: ignore[attr-defined]
    return known


def walk(node: ast.AST) -> list[ast.AST]:
    """``ast.walk`` over ``child_nodes``, in the same order."""
    found: list[ast.AST] = [node]
    for part in found:
        found.extend(child_nodes(part))
    return found


class SqlBinding(NamedTuple):
    """Known text of an SQL expression, where it was declared, and its unread parts."""

    text: str
    lines: frozenset[int] = frozenset()
    holes: tuple[str, ...] = ()


def _definition_time(node: ast.AST) -> list[ast.AST]:
    """Parts of a nested def that run in the enclosing scope: defaults, decorators, bases."""
    if not isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        return []
    body: set[int] = {id(part) for part in node.body}
    return [part for part in child_nodes(node) if id(part) not in body]


def _sql_scope_nodes(node: ast.AST) -> Iterable[ast.AST]:
    stack: list[ast.AST] = list(reversed(getattr(node, "body", [])))
    while stack:
        part: ast.AST = stack.pop()
        yield part
        if isinstance(part, ast.Lambda):
            continue
        if isinstance(part, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            stack.extend(reversed(_definition_time(part)))
            continue
        stack.extend(reversed(child_nodes(part)))


def _is_placeholders(expr: ast.AST) -> bool:
    """``",".join("?" * n)`` and its list and generator forms: any number of ``?``."""
    if not (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Attribute)
        and expr.func.attr == "join"
        and (_const_str(expr.func.value) or "").strip() == ","
        and len(expr.args) == 1
    ):
        return False
    items: ast.AST = expr.args[0]
    if isinstance(items, ast.BinOp) and isinstance(items.op, ast.Mult):
        items = items.left if not isinstance(items.left, ast.Call) else items.right
    if isinstance(items, (ast.GeneratorExp, ast.ListComp)):
        items = items.elt
    elif isinstance(items, (ast.List, ast.Tuple)) and len(items.elts) == 1:
        items = items.elts[0]
    return _PLACEHOLDER.fullmatch(_const_str(items) or "") is not None


def _sql_hole(expr: ast.AST) -> SqlBinding:
    return SqlBinding(_SQL_DYNAMIC, holes=(ast.unparse(expr),))


def _sql_text(expr: ast.AST, bindings: dict[str, SqlBinding]) -> SqlBinding:
    literal: str | None = _const_str(expr)
    if literal is not None:
        return SqlBinding(literal)
    if _is_placeholders(expr):
        return SqlBinding("?")
    if isinstance(expr, ast.Name):
        return bindings.get(expr.id) or _sql_hole(expr)
    if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name):
        return bindings.get(f"{expr.value.id}.{expr.attr}") or _sql_hole(expr)
    if isinstance(expr, ast.JoinedStr):
        values: list[SqlBinding] = [
            _sql_text(part.value if isinstance(part, ast.FormattedValue) else part, bindings)
            if not isinstance(part, ast.FormattedValue)
            or (part.conversion == -1 and part.format_spec is None)
            else _sql_hole(part.value)
            for part in expr.values
        ]
    elif isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        values = [_sql_text(expr.left, bindings), _sql_text(expr.right, bindings)]
    else:
        return _sql_hole(expr)
    return SqlBinding(
        "".join(value.text for value in values),
        frozenset().union(*(value.lines for value in values)),
        tuple(hole for value in values for hole in value.holes),
    )


def _sql_bound_names(
    node: ast.AST, nodes: list[ast.AST], rebound: frozenset[str]
) -> dict[str, int]:
    bound: dict[str, int] = {}

    def bind(name: str) -> None:
        bound[name] = bound.get(name, 0) + 1

    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for arg in child_nodes(node.args):
            if isinstance(arg, ast.arg):
                bind(arg.arg)
    for part in nodes:
        if isinstance(part, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            bind(part.name)
        elif isinstance(part, ast.Name) and isinstance(part.ctx, (ast.Store, ast.Del)):
            bind(part.id)
        elif isinstance(part, (ast.Import, ast.ImportFrom)):
            for alias in part.names:
                bind(alias.asname or alias.name.split(".")[0])
        elif isinstance(part, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and part.name:
            bind(part.name)
        elif isinstance(part, ast.MatchMapping) and part.rest:
            bind(part.rest)
    for name in rebound:
        bind(name)
    return bound


def sql_rebound_names(tree: ast.Module) -> frozenset[str]:
    """Names some function declares ``global`` or ``nonlocal``: their value is not one constant."""
    return frozenset(
        name
        for part in walk(tree)
        if isinstance(part, (ast.Global, ast.Nonlocal))
        for name in part.names
    )


def _block_ends(nodes: list[ast.AST]) -> dict[int, int]:
    """Last line of the innermost statement block that holds each nested statement."""
    return {
        id(stmt): block[-1].end_lineno or 0
        for part in nodes
        for name in ("body", "orelse", "finalbody")
        if isinstance(block := getattr(part, name, None), list) and block
        for stmt in block
    }


def _declare_sql(stmt: ast.AST, bound: dict[str, int], bindings: dict[str, SqlBinding]) -> None:
    if not isinstance(stmt, (ast.Assign, ast.AnnAssign)) or stmt.value is None:
        return
    targets: list[ast.expr] = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
    value: SqlBinding = _sql_text(stmt.value, bindings)
    for target in targets:
        if (
            isinstance(target, ast.Name)
            and bound.get(target.id) == 1
            and value.text != _SQL_DYNAMIC
        ):
            bindings[target.id] = value._replace(lines=value.lines | {stmt.lineno})


def sql_bindings(tree: ast.Module) -> dict[str, SqlBinding]:
    """Collect single-assignment, module-level string expressions in declaration order."""
    bound: dict[str, int] = _sql_bound_names(
        tree, list(_sql_scope_nodes(tree)), sql_rebound_names(tree)
    )
    bindings: dict[str, SqlBinding] = {}
    for stmt in tree.body:
        _declare_sql(stmt, bound, bindings)
    return bindings


def class_sql_bindings(
    tree: ast.Module, module: dict[str, SqlBinding]
) -> dict[ast.AST, dict[str, SqlBinding]]:
    """Method -> ``self.NAME`` texts, for constants its class body assigns once.

    A name that any other class body or any attribute assignment in the module sets as well,
    or that appears as a string (``setattr``), is not one constant.
    """
    classes: list[ast.ClassDef] = [n for n in walk(tree) if isinstance(n, ast.ClassDef)]
    bodies: list[tuple[ast.ClassDef, dict[str, int]]] = [
        (cls, _sql_bound_names(cls, list(_sql_scope_nodes(cls)), frozenset())) for cls in classes
    ]
    seen: Counter[str] = Counter(name for _, bound in bodies for name in bound)
    for part in walk(tree):
        if isinstance(part, ast.Attribute) and not isinstance(part.ctx, ast.Load):
            seen[part.attr] += 1
        elif isinstance(part, ast.Constant) and isinstance(part.value, str):
            seen[part.value] += 1
    out: dict[ast.AST, dict[str, SqlBinding]] = {}
    for cls, bound in bodies:
        known: dict[str, SqlBinding] = {k: v for k, v in module.items() if k not in bound}
        for stmt in cls.body:
            _declare_sql(stmt, bound, known)
        constants = {k: v for k, v in known.items() if k in bound and seen[k] == 1}
        for method in cls.body:
            if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)) and constants:
                first: list[ast.arg] = [*method.args.posonlyargs, *method.args.args][:1]
                nodes = list(_sql_scope_nodes(method))
                own = _sql_bound_names(method, nodes, frozenset())
                if first and own[first[0].arg] == 1 and not _is_static(method):
                    out[method] = {f"{first[0].arg}.{k}": v for k, v in constants.items()}
    return out


def _is_static(method: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return any(isinstance(d, ast.Name) and d.id == "staticmethod" for d in method.decorator_list)


def _is_sink(expr: ast.AST, aliases: frozenset[str]) -> bool:
    """Whether the expression evaluates to an execute method or a name bound to one."""
    if isinstance(expr, ast.Attribute):
        return expr.attr in _SQL_SINKS and isinstance(expr.ctx, ast.Load)
    if isinstance(expr, ast.Name):
        return expr.id in aliases and isinstance(expr.ctx, ast.Load)
    if isinstance(expr, ast.IfExp):
        return _is_sink(expr.body, aliases) or _is_sink(expr.orelse, aliases)
    return (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "getattr"
        and len(expr.args) > 1
        and _const_str(expr.args[1]) in _SQL_SINKS
    )


def _name_assignments(node: ast.AST) -> Iterable[tuple[str, ast.expr]]:
    """``name = value`` pairs, including annotated, walrus and unpacked forms."""
    if isinstance(node, ast.Assign):
        pairs: list[tuple[ast.expr, ast.expr]] = [(t, node.value) for t in node.targets]
    elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
        pairs = [(node.target, node.value)]
    else:
        return
    for target, value in pairs:
        if isinstance(target, ast.Name):
            yield target.id, value
        elif (
            isinstance(target, (ast.Tuple, ast.List))
            and isinstance(value, (ast.Tuple, ast.List))
            and len(target.elts) == len(value.elts)
        ):
            for item, part in zip(target.elts, value.elts, strict=True):
                if isinstance(item, ast.Name):
                    yield item.id, part


def _sink_names(nodes: Iterable[ast.AST], known: frozenset[str]) -> frozenset[str]:
    """Names bound to an execute method, following ``second = first`` chains."""
    assigned: list[tuple[str, ast.expr]] = [
        pair for node in nodes for pair in _name_assignments(node)
    ]
    names: set[str] = set()
    while True:
        found: set[str] = {
            name for name, value in assigned if _is_sink(value, known | frozenset(names))
        }
        if found <= names:
            return frozenset(names)
        names |= found


def sql_sink_aliases(tree: ast.Module) -> frozenset[str]:
    """Every name anywhere in the module that is bound to an execute method."""
    return _sink_names(walk(tree), frozenset())


def _sql_name(token: str) -> str | None:
    if _SQL_DYNAMIC in token:
        return None
    first: str = token[:1]
    # SQLite also accepts legacy single-quoted identifiers in table positions.
    if first in ('"', "'", "`", "[") and len(token) >= 2:
        return token[1:-1].replace(first * 2, first).lower()
    lowered: str = token.lower()
    return lowered if _SQL_IDENTIFIER.fullmatch(token) and lowered not in _SQL_RESERVED else None


SqlAccess = tuple[str, str, str, tuple[str, ...]]
ANY_COLUMN: str = "*"


def _sql_tables(text: str) -> tuple[list[SqlAccess], set[str]]:
    """Recognise SQLite DML table tokens and scoped CTE aliases without running SQL.

    An access is (table, operation, window, written columns). ``*`` stands for every
    column, or for columns chosen at runtime.
    """
    tokens: list[str] = [t for t in _SQL_TOKENS.findall(text) if not t.startswith(("--", "/*"))]
    pairs: dict[int, int] = {}
    stack: list[int] = []
    reasons: set[str] = set()
    for i, token in enumerate(tokens):
        if token == "(":
            stack.append(i)
        elif token == ")":
            if not stack:
                return [], {"unbalanced SQL parentheses"}
            pairs[stack.pop()] = i
    if stack:
        return [], {"unbalanced SQL parentheses"}

    accesses: list[SqlAccess] = []
    words: list[str] = [t.lower() for t in tokens]

    def at(i: int) -> str:
        return words[i] if i < len(words) else ""

    def top(lo: int, end: int) -> Iterable[int]:
        i: int = lo
        while i < end:
            yield i
            i = pairs.get(i, i) + 1

    def names(lo: int, end: int) -> set[str]:
        """A comma-separated column list; anything but a plain name may be any column."""
        return {_sql_name(tokens[i]) or ANY_COLUMN for i in range(lo, end) if tokens[i] != ","}

    def assigned(lo: int, end: int) -> set[str]:
        """Columns on the left of a SET list. A part read at runtime may add any column."""
        found: set[str] = set()
        expect: bool = True
        for i in top(lo, end):
            if at(i) in ("where", "from", "returning"):
                break
            if any(_SQL_DYNAMIC in token for token in tokens[i : pairs.get(i, i) + 1]):
                found.add(ANY_COLUMN)
            elif expect:
                found |= names(i + 1, pairs[i]) if i in pairs else names(i, i + 1)
            expect = tokens[i] == ","
        return found or {ANY_COLUMN}

    def written(lo: int, end: int, op: str) -> tuple[str, ...]:
        """Columns written by the statement whose table name ends before ``lo``."""
        if at(lo) == "as":
            lo += 2
        found: set[str] = set()
        if op == "insert":
            found = names(lo + 1, pairs[lo]) if lo in pairs else {ANY_COLUMN}
            if any(_SQL_DYNAMIC in token for token in tokens[lo:end]):
                found.add(ANY_COLUMN)
        for i in top(lo, end):
            if at(i) == "set" and (op == "update" or at(i - 1) == "update"):
                found |= assigned(i + 1, end)
        return tuple(sorted(found or {ANY_COLUMN}))

    def table(i: int, end: int, op: str, window: str, ctes: set[str], whole: bool = False) -> int:
        if i < end and at(i) == "(":
            if at(i + 1) not in ("select", "with", "values"):
                reasons.add("unsupported parenthesized SQL relation")
            return i
        if i >= end:
            reasons.add("missing SQL table expression")
            return i
        name: str | None = _sql_name(tokens[i])
        if name is None:
            reasons.add("unresolved SQL table expression")
            return i
        qualified: bool = at(i + 1) == "."
        if qualified:
            i += 2
            name = _sql_name(tokens[i]) if i < end else None
        if name is None:
            reasons.add("unresolved qualified SQL table expression")
        elif op == "select" and at(i + 1) == "(":
            if name not in ("json_each", "json_tree"):  # these read their argument only
                reasons.add("SQL table-valued function")
        elif op != "select" or qualified or name not in ctes:
            columns: tuple[str, ...] = ()
            if op != "select":
                whole = whole or op == "delete"
                columns = (ANY_COLUMN,) if whole else written(i + 1, end, op)
            accesses.append((name, op, window, columns))
        return i

    def statement(lo: int, end: int, inherited: set[str], depth: int) -> bool:
        if lo >= end:
            return True
        if depth > 64:
            reasons.add("SQL nesting limit")
            return False
        ctes: set[str] = set(inherited)
        with_queries: list[tuple[int, int]] = []
        if at(lo) == "with":
            lo += 1
            if at(lo) == "recursive":
                lo += 1
            while lo < end:
                name: str | None = _sql_name(tokens[lo])
                if name is None:
                    reasons.add("unsupported SQL CTE name")
                    return False
                lo = pairs.get(lo + 1, lo + 1) if at(lo + 1) == "(" else lo
                if at(lo + 1) != "as":
                    reasons.add("unsupported SQL CTE declaration")
                    return False
                lo += 2
                if at(lo) == "not":
                    lo += 1
                if at(lo) == "materialized":
                    lo += 1
                if lo not in pairs:
                    reasons.add("unsupported SQL CTE body")
                    return False
                ctes.add(name)
                with_queries.append((lo + 1, pairs[lo]))
                lo = pairs[lo] + 1
                if at(lo) != ",":
                    break
                lo += 1
            for left, right in with_queries:
                statement(left, right, ctes, depth + 1)

        head: str = at(lo)
        if head == "attach":
            reasons.add(SQL_ATTACH)
            return True
        if head in _SQL_CONTROL or tokens[lo:end] in (["VACUUM"], ["vacuum"]):
            return True
        if head in ("insert", "replace"):
            target: int = lo + (3 if at(lo + 1) == "or" else 1)
            if at(target) == "into":
                whole: bool = head == "replace" or at(lo + 2) == "replace"
                table(target + 1, end, "insert", "full", ctes, whole)
        elif head == "update":
            table(lo + (3 if at(lo + 1) == "or" else 1), end, "update", "full", ctes)
        elif head == "delete" and at(lo + 1) == "from":
            table(lo + 2, end, "delete", "full", ctes)

        positions: list[int] = list(top(lo, end))
        limit: int | None = next((i for i in positions if at(i) == "limit"), None)
        if (
            limit is None
            or at(limit + 1) == "-"
            or at(limit + 1) in ("0", "1")
            and at(limit + 2) != ","
        ):
            window: str = "full"
        else:
            order: int | None = next(
                (i for i in positions if at(i) == "order" and at(i + 1) == "by"), None
            )
            newest: bool = order is not None and any(
                at(i) == "desc" and order < i < limit for i in positions
            )
            window = "newest_n" if newest else "oldest_n"
        select_seen: bool = False
        tables_active: bool = False
        consumed: int = -1
        for i in positions:
            token: str = at(i)
            if token == "with" and head in ("insert", "replace"):
                return statement(i, end, ctes, depth + 1)
            if i in pairs:
                statement(i + 1, pairs[i], ctes, depth + 1)
            if token == "select":
                select_seen = True
            if i <= consumed:
                continue
            if token in _SQL_CLAUSES:
                tables_active = False
            if (
                (token == "from" and (select_seen or head == "update"))
                or token == "join"
                and tables_active
                or token == ","
                and tables_active
            ):
                tables_active = True
                consumed = table(i + 1, end, "select", window, ctes)
        return head in _SQL_DML

    start: int = 0
    for i in top(0, len(tokens)):
        if tokens[i] == ";":
            if not statement(start, i, set(), 0):
                reasons.add("unsupported SQL statement")
            start = i + 1
    if not statement(start, len(tokens), set(), 0):
        reasons.add("unsupported SQL statement")
    return accesses, reasons


def _lambda_nodes(expr: ast.AST) -> Iterable[ast.AST]:
    """Nodes of one lambda expression in source order, not entering nested lambdas."""
    stack: list[ast.AST] = [expr]
    while stack:
        part: ast.AST = stack.pop()
        yield part
        if not isinstance(part, ast.Lambda):
            stack.extend(reversed(child_nodes(part)))


def _with_lambda_bodies(
    nodes: Iterable[ast.AST], shadowed: frozenset[str] = frozenset()
) -> Iterable[tuple[ast.AST, frozenset[str]]]:
    """Each node with the lambda parameters hiding outer names there.

    Kept apart from binding collection: a lambda parameter is not a binding of the
    enclosing scope and must not hide its constants outside the lambda.
    """
    for part in nodes:
        yield part, shadowed
        if not isinstance(part, ast.Lambda):
            continue
        params: frozenset[str] = frozenset(
            arg.arg for arg in child_nodes(part.args) if isinstance(arg, ast.arg)
        )
        for default in [*part.args.defaults, *part.args.kw_defaults]:
            if default is not None:
                yield from _with_lambda_bodies(_lambda_nodes(default), shadowed)
        yield from _with_lambda_bodies(_lambda_nodes(part.body), shadowed | params)


def _listed(function: str, limitation: dict[str, Any]) -> dict[str, Any]:
    """A limitation as the explorer reports it; the site identity serves the contract checker."""
    return {"function": function, **{k: v for k, v in limitation.items() if k != "sql"}}


def sql_wrappers(tree: ast.Module) -> dict[str, tuple[int, str]]:
    """Functions of this module that execute one of their own parameters as SQL.

    Name to (argument position at the call, parameter name). Their callers hold the SQL.
    """
    methods: set[int] = {
        id(part) for cls in walk(tree) if isinstance(cls, ast.ClassDef) for part in cls.body
    }
    found: dict[str, tuple[int, str]] = {}
    executed: list[tuple[int, str]] = []
    for call in walk(tree):
        if isinstance(call, ast.Call) and _is_sink(call.func, frozenset()):
            sql: ast.AST | None = call.args[0] if call.args else _kw(call, "sql")
            if isinstance(sql, ast.Name):
                executed.append((call.lineno, sql.id))
    for fn in walk(tree) if executed else ():
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        params: list[str] = [arg.arg for arg in [*fn.args.posonlyargs, *fn.args.args]]
        keyword_only: list[str] = [arg.arg for arg in fn.args.kwonlyargs]
        bound: bool = id(fn) in methods and not any(
            isinstance(d, ast.Name) and d.id == "staticmethod" for d in fn.decorator_list
        )
        for line, name in executed:
            if fn.lineno <= line <= (fn.end_lineno or 0) and name in params + keyword_only:
                found[fn.name] = (params.index(name) - bound if name in params else -1, name)
    return found


def _wrapped_sql(call: ast.Call, wrappers: dict[str, tuple[int, str]]) -> ast.AST | None:
    name: str = getattr(call.func, "id", None) or getattr(call.func, "attr", "")
    if name not in wrappers:
        return None
    position, keyword = wrappers[name]
    return call.args[position] if 0 <= position < len(call.args) else _kw(call, keyword)


def _bounded(text: str) -> str:
    line: str = _one_line(text)
    if len(line) <= MAX_SITE_CHARS:
        return line
    return f"{line[:MAX_SITE_CHARS]}...#{hashlib.sha256(line.encode()).hexdigest()[:12]}"


def _binds(part: ast.AST, names: set[str]) -> bool:
    """Whether this node gives one of ``names`` its value or adds to it."""
    targets: list[ast.AST] = []
    if isinstance(part, ast.Assign):
        targets = list(part.targets)
    elif isinstance(
        part,
        (ast.AnnAssign, ast.AugAssign, ast.NamedExpr, ast.For, ast.AsyncFor, ast.comprehension),
    ):
        targets = [part.target]
    elif (
        isinstance(part, ast.Call)
        and isinstance(part.func, ast.Attribute)
        and part.func.attr in ("append", "extend", "insert")
    ):
        return isinstance(part.func.value, ast.Name) and part.func.value.id in names
    return any(isinstance(n, ast.Name) and n.id in names for t in targets for n in walk(t))


def _built_by(sql: ast.AST, nodes: list[ast.AST], constants: dict[str, SqlBinding]) -> list[str]:
    """The code in this function, and the module constants, that the statement text comes from."""
    names: set[str] = {n.id for n in walk(sql) if isinstance(n, ast.Name)}
    used: list[ast.AST] = []
    while True:
        used = [part for part in nodes if _binds(part, names)]
        sources = [
            [p.target, p.iter] if isinstance(p, (ast.For, ast.AsyncFor, ast.comprehension)) else [p]
            for p in used
        ]
        found = {
            n.id for source in sources for p in source for n in walk(p) if isinstance(n, ast.Name)
        }
        if found <= names:
            break
        names |= found
    code: list[str] = [" in ".join(ast.unparse(p) for p in source) for source in sources]
    return code + [
        f"{name}: {_one_line(constants[name].text)}" for name in sorted(names) if name in constants
    ]


def _one_line(text: str) -> str:
    return " ".join(text.replace(_SQL_DYNAMIC, "{}").split())


def _sql_site(
    sql: ast.AST,
    value: SqlBinding,
    tables: Iterable[SqlAccess],
    nodes: list[ast.AST],
    constants: dict[str, SqlBinding],
    script: bool,
) -> str:
    """Stable identity of an unresolved statement: what it is known to touch, and its unread parts.

    When no table is known, or a script may hold further statements, the text that is known
    and the code that builds the rest are part of the identity.
    """
    if not value.holes:
        text: str = _bounded(value.text)
        if _one_line(value.text) != value.text:
            return f"{text} text#{hashlib.sha256(value.text.encode()).hexdigest()[:12]}"
        return text
    known: list[str] = sorted({f"{op} {name}" for name, op, *_ in tables})
    if script:
        known = []
    site: str = f"{', '.join(known) or 'unknown table'} <- {'; '.join(dict.fromkeys(value.holes))}"
    if known:
        digest: str = hashlib.sha256(value.text.encode()).hexdigest()[:12]
        return f"{_bounded(site)} text#{digest}"
    built: list[str] = _built_by(sql, nodes, constants)
    text: str = _one_line(value.text)
    if not built and text == "{}":
        return _bounded(site)
    digest: str = hashlib.sha256("\n".join([text, *built]).encode()).hexdigest()[:12]
    return f"{_bounded(site)} built#{digest}"


def sql_analysis(
    node: ast.AST,
    module_bindings: dict[str, SqlBinding],
    module_sinks: frozenset[str] = frozenset(),
    wrappers: dict[str, tuple[int, str]] | None = None,
    rebound: frozenset[str] = frozenset(),
    attributes: dict[str, SqlBinding] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Attribute possible table accesses to execute calls, preserving declaration lines."""
    nodes: list[ast.AST] = list(_sql_scope_nodes(node))
    bound: dict[str, int] = _sql_bound_names(node, nodes, rebound)
    bindings: dict[str, SqlBinding] = {
        name: value for name, value in module_bindings.items() if name not in bound
    }
    constants: dict[str, SqlBinding] = dict(bindings)
    bindings |= attributes or {}
    accesses: list[dict[str, Any]] = []
    limitations: list[dict[str, Any]] = []
    direct_body: set[ast.AST] = set(getattr(node, "body", []))
    ends: dict[int, int] = (
        _block_ends(nodes) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else {}
    )
    visible_until: dict[str, int] = {}  # a declaration inside a block ends with that block
    # A name bound here wins over a module-wide alias; free names (closures) inherit it.
    sinks: frozenset[str] = frozenset(n for n in module_sinks if n not in bound)
    sinks |= _sink_names(nodes, sinks)
    scoped: list[tuple[ast.AST, frozenset[str]]] = list(_with_lambda_bodies(nodes))
    handled: set[ast.AST] = set()
    escapes: list[int] = []
    for part, shadowed in scoped:
        if part in direct_body:
            _declare_sql(part, bound, bindings)
        elif id(part) in ends:
            _declare_sql(part, bound, bindings)
            for name, _ in _name_assignments(part):
                visible_until[name] = ends[id(part)]
        local: frozenset[str] = sinks - shadowed
        for _, value in _name_assignments(part):
            if _is_sink(value, local):
                handled.add(value)
                if isinstance(node, ast.ClassDef) and part in direct_body:
                    escapes.append(part.lineno)  # called as an attribute we cannot follow
        if not isinstance(part, ast.Call):
            continue
        # (SQL expression, reached through an alias or a passed reference)
        executions: list[tuple[ast.AST, bool]] = []
        if _is_sink(part.func, local):
            handled.add(part.func)
            sql: ast.AST | None = part.args[0] if part.args else _kw(part, "sql")
            if sql is not None:
                executions.append((sql, not isinstance(part.func, ast.Attribute)))
        wrapped: ast.AST | None = _wrapped_sql(part, wrappers or {})
        if wrapped is not None:
            executions.append((wrapped, False))
        for index, argument in enumerate(part.args):
            if _is_sink(argument, local):
                handled.add(argument)
                if index + 1 < len(part.args):
                    executions.append((part.args[index + 1], True))
                else:
                    escapes.append(part.lineno)
        # Resolved here, so only declarations walked so far apply within this scope.
        visible: dict[str, SqlBinding] = {
            name: value
            for name, value in bindings.items()
            if name not in shadowed and part.lineno <= visible_until.get(name, part.lineno)
        }
        for sql, indirect in executions:
            value_text: SqlBinding = _sql_text(sql, visible)
            text: str = value_text.text
            tables, reasons = ([], set()) if text == _SQL_DYNAMIC else _sql_tables(text)
            if _SQL_DYNAMIC in text:
                reasons.add("dynamic SQL expression")
            if _SQL_PRAGMA.match(text) and getattr(part.func, "attr", "") == "execute":
                reasons = set()  # one PRAGMA, whatever its value; it reads no table
            unresolved: bool = indirect and text == _SQL_DYNAMIC
            flag: dict[str, bool] = {"indirect": True} if unresolved else {}
            # An alias may stand for executescript, which runs every statement in its text.
            script: bool = wrapped is None and (
                getattr(part.func, "attr", "executescript") == "executescript"
            )
            site: str = (
                _sql_site(sql, value_text, tables, nodes, constants, script) if reasons else ""
            )
            limitations.extend(
                {"line": part.lineno, "detail": reason, **({} if index else {"sql": site}), **flag}
                for index, reason in enumerate(sorted(reasons))
            )
            for table, op, window, columns in sorted(set(tables)):
                accesses.append(
                    {
                        "table": table,
                        "mode": "read" if op == "select" else "write",
                        "op": op,
                        "line": part.lineno,
                        "window": window,
                        "declaration_lines": sorted(value_text.lines),
                        "dynamic": bool(reasons),
                        **({"columns": list(columns)} if columns else {}),
                    }
                )
    escapes.extend(
        part.lineno
        for part, shadowed in scoped
        if isinstance(part, ast.expr) and part not in handled and _is_sink(part, sinks - shadowed)
    )
    if isinstance(node, ast.Module):
        used: set[str] = {
            n.id for n in walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
        }
        escapes.extend(
            stmt.lineno
            for stmt in node.body
            for name, value in _name_assignments(stmt)
            if name not in used and _is_sink(value, sinks)
        )
    limitations.extend(
        {
            "line": line,
            "detail": "execute passed on without resolvable SQL",
            "sql": "",
            "indirect": True,
        }
        for line in sorted(set(escapes))
    )
    return accesses, limitations


def data_access(node: ast.AST) -> list[dict[str, Any]]:
    """Possible SQL table access facts from a single lexical body."""
    return sql_analysis(node, sql_bindings(node) if isinstance(node, ast.Module) else {})[0]


MIN_FP_NODES: int = 12


class _Rename(ast.NodeTransformer):
    """Alpha-rename local names, drop annotations/docstrings/function names: the body's behaviour shape remains."""

    def __init__(self, local: list[str]) -> None:
        self.ids: dict[str, str] = {n: f"v{i}" for i, n in enumerate(local)}

    def visit_Name(self, node: ast.Name) -> ast.AST:  # noqa: N802
        return ast.copy_location(ast.Name(id=self.ids.get(node.id, node.id), ctx=node.ctx), node)

    def visit_arg(self, node: ast.arg) -> ast.AST:
        return ast.arg(arg=self.ids.get(node.arg, node.arg), annotation=None)

    def visit_Constant(self, node: ast.Constant) -> ast.AST:  # noqa: N802
        if isinstance(node.value, str) and not _SQL_STMT.search(node.value):
            return ast.Constant(value="S")
        if isinstance(node.value, str):
            return ast.Constant(value=" ".join(node.value.lower().split()))
        return node

    def _fn(self, node: Any) -> ast.AST:
        self.generic_visit(node)
        node.name, node.returns, node.decorator_list = "_", None, []
        return node

    visit_FunctionDef = visit_AsyncFunctionDef = _fn  # noqa: N815


def fingerprint(fn: ast.AST) -> dict[str, Any] | None:
    """Behaviour-shape fingerprint of a def: hash of the alpha-renamed body + callee set + arity.

    Equal hashes mean the same operations in the same order over the same non-local names, whatever the function,
    its locals or its parameters are called.
    """
    body: list[ast.stmt] = list(getattr(fn, "body", []))
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    wrapper: ast.Module = ast.Module(body=copy.deepcopy(body), type_ignores=[])
    size: int = sum(1 for _ in ast.walk(wrapper))
    if size < MIN_FP_NODES:
        return None
    args: ast.arguments = fn.args  # type: ignore[attr-defined]
    params: list[str] = [a.arg for a in [*args.posonlyargs, *args.args, *args.kwonlyargs]]
    local: list[str] = list(params)
    for n in ast.walk(wrapper):
        if (
            isinstance(n, ast.Name)
            and isinstance(n.ctx, (ast.Store, ast.Del))
            and n.id not in local
        ):
            local.append(n.id)
        elif isinstance(n, ast.ExceptHandler) and n.name and n.name not in local:
            local.append(n.name)
    header: ast.Module = ast.Module(
        body=[
            ast.Expr(
                value=ast.Tuple(
                    elts=[ast.Name(id=x, ctx=ast.Load()) for x in params], ctx=ast.Load()
                )
            )
        ],
        type_ignores=[],
    )
    norm: _Rename = _Rename(local)
    text: str = ast.dump(norm.visit(header), annotate_fields=False) + ast.dump(
        norm.visit(wrapper), annotate_fields=False
    )
    callees: list[str] = sorted(
        {c["name"] for c in call_sites(fn) if c["kind"] != "dynamic" and c["name"]}
    )
    return {
        "h": hashlib.sha1(text.encode()).hexdigest()[:16],
        "size": size,
        "nparams": len(params),
        "callees": callees,
    }


def call_sites(fn: ast.AST) -> list[dict[str, Any]]:
    """Calls and spawned function references in a def body, excluding nested def/class bodies.

    kind: 'call' (direct), 'dynamic' (callee is not a Name/Attribute chain),
    'spawned_call' (a call passed into create_task/submit/Thread/...), 'spawn_ref'
    (a function reference handed to such a scheduler).
    """
    nodes: list[ast.AST] = []
    stack: list[ast.AST] = list(getattr(fn, "body", []))
    while stack:
        n: ast.AST = stack.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            stack.extend(getattr(n, "decorator_list", []))
            continue
        nodes.append(n)
        stack.extend(ast.iter_child_nodes(n))
    awaited: set[int] = {
        id(n.value) for n in nodes if isinstance(n, ast.Await) and isinstance(n.value, ast.Call)
    }
    spawned: set[int] = set()
    refs: list[dict[str, Any]] = []
    for n in nodes:
        if isinstance(n, ast.Call) and (dotted(n.func) or "").split(".")[-1] in SPAWN_CALLEES:
            for a in [*n.args, *(k.value for k in n.keywords)]:
                ref: str | None = dotted(a) if isinstance(a, (ast.Name, ast.Attribute)) else None
                if isinstance(a, ast.Call):
                    spawned.add(id(a))
                elif ref:
                    refs.append(
                        {
                            "line": a.lineno,
                            "text": ref,
                            "name": ref.split(".")[-1],
                            "awaited": False,
                            "kind": "spawn_ref",
                        }
                    )
    out: list[dict[str, Any]] = []
    for n in nodes:
        if isinstance(n, ast.Call):
            text: str | None = dotted(n.func)
            kind: str = "spawned_call" if id(n) in spawned else ("call" if text else "dynamic")
            out.append(
                {
                    "line": n.lineno,
                    "text": text or "<dynamic>",
                    "name": (text or "").split(".")[-1],
                    "awaited": id(n) in awaited,
                    "kind": kind,
                }
            )
    out.extend(refs)
    out.sort(key=lambda c: (c["line"], c["text"], c["kind"]))
    return out
