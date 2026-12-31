"""Where a module opens a database connection. Source only: nothing is imported or opened.

A site is every place that takes hold of a connection constructor, not only a call to it:
``opener = sqlite3.connect`` hands the same power to code that never names ``connect``.
Import aliases are followed. A class such as ``sqlite3.Connection`` also appears in type
positions and ``isinstance`` checks, and those are not sites.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Iterator
from typing import Any

from pyast_adapter import child_nodes, walk

BUILT_IN: tuple[str, ...] = (
    "sqlite3.connect",
    "sqlite3.Connection",
    "aiosqlite.connect",
    "apsw.Connection",
    "sqlalchemy.create_engine",
)
_DRIVERS: frozenset[str] = frozenset(name.split(".")[0] for name in BUILT_IN)
_TYPE_CHECKS: frozenset[str] = frozenset({"isinstance", "issubclass", "cast"})
_IMPORTERS: frozenset[str] = frozenset({"importlib.import_module", "__import__"})


def _canonical(dotted: str) -> str:
    """``src.x.sqlite3.dbapi2.connect`` and ``_sqlite3.connect`` are ``sqlite3.connect``."""
    parts: list[str] = [part for part in dotted.split(".") if part != "dbapi2"]
    parts = ["sqlite3" if part == "_sqlite3" else part for part in parts]
    start: int = max((i for i, part in enumerate(parts) if part in _DRIVERS), default=0)
    return ".".join(parts[start:])


def _text(expr: ast.AST | None) -> str:
    return expr.value if isinstance(expr, ast.Constant) and isinstance(expr.value, str) else ""


class _Names:
    """Dotted origin of names and expressions, following imports and module aliases."""

    def __init__(self, nodes: list[ast.AST], defined: dict[str, str]) -> None:
        self.known: dict[str, str] = {"__import__": "__import__"}
        assigned: list[tuple[str, ast.expr]] = []
        for node in nodes:
            if isinstance(node, ast.Import):
                for item in node.names:
                    origin: str = item.name if item.asname else item.name.split(".")[0]
                    self.known[item.asname or origin] = origin
            elif isinstance(node, ast.ImportFrom):
                for item in node.names:
                    self.known[item.asname or item.name] = f"{node.module or ''}.{item.name}"
            elif isinstance(node, ast.Assign):
                assigned += [(t.id, node.value) for t in node.targets if isinstance(t, ast.Name)]
            elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
                if isinstance(node.target, ast.Name):
                    assigned.append((node.target.id, node.value))
            elif isinstance(node, ast.ClassDef) and node.name in defined:
                self.known[node.name] = defined[node.name]
        for _ in range(len(assigned)):
            fresh: dict[str, str] = {
                name: origin
                for name, value in assigned
                if name not in self.known and (origin := self.origin(value)) in _DRIVERS
            }
            if not fresh:
                break
            self.known |= fresh

    def origin(self, expr: ast.AST) -> str:
        """Canonical dotted name of the expression, or an empty string."""
        if isinstance(expr, ast.Name):
            return _canonical(self.known.get(expr.id, ""))
        if isinstance(expr, ast.Attribute):
            base: str = self.origin(expr.value)
            return _canonical(f"{base}.{expr.attr}") if base else ""
        if isinstance(expr, ast.Call) and expr.args:
            called: str = self.origin(expr.func)
            if called in _IMPORTERS:
                return _canonical(_text(expr.args[0]))
            if isinstance(expr.func, ast.Name) and expr.func.id == "getattr" and len(expr.args) > 1:
                holder: str = self.origin(expr.args[0])
                attribute: str = _text(expr.args[1])
                return _canonical(f"{holder}.{attribute}") if holder and attribute else ""
        if isinstance(expr, ast.Subscript) and self.origin(expr.value) == "sys.modules":
            return _canonical(_text(expr.slice))
        return ""


def _is_type_position(node: ast.AST, parents: dict[int, ast.AST]) -> bool:
    """Whether a class is only named as a type, or read through one of its attributes."""
    child: ast.AST = node
    while (parent := parents.get(id(child))) is not None:
        if isinstance(parent, ast.Attribute):
            return True
        if isinstance(parent, ast.arg) or getattr(parent, "returns", None) is child:
            return True
        if isinstance(parent, ast.AnnAssign):
            return parent.annotation is child
        if isinstance(parent, ast.Subscript):
            return parent.slice is child
        if isinstance(parent, ast.Call):
            name: str = getattr(parent.func, "id", "") or getattr(parent.func, "attr", "")
            return parent.func is not child and name in _TYPE_CHECKS
        if not isinstance(parent, (ast.BinOp, ast.Tuple)):
            return False
        child = parent
    return False


def _read_only(call: ast.AST | None, opener: ast.AST) -> bool:
    """``connect("file:...?mode=ro", uri=True)`` with the mode visible in the source."""
    if not isinstance(call, ast.Call) or call.func is not opener or not call.args:
        return False
    uri: bool = any(
        k.arg == "uri" and isinstance(k.value, ast.Constant) and k.value.value is True
        for k in call.keywords
    )
    text: str = "".join(_text(part) for part in walk(call.args[0]))
    return uri and _always_read_only(call.args[0]) and "mode=rw" not in text


def _always_read_only(expr: ast.AST) -> bool:
    """Whether ``mode=ro`` is there whichever branch a conditional inside the target takes."""
    if isinstance(expr, ast.IfExp):
        return _always_read_only(expr.body) and _always_read_only(expr.orelse)
    if isinstance(expr, ast.BoolOp):
        return all(map(_always_read_only, expr.values))
    return "mode=ro" in _text(expr) or any(map(_always_read_only, child_nodes(expr)))


def _owned_nodes(tree: ast.Module) -> Iterator[tuple[ast.AST, str]]:
    stack: list[tuple[ast.AST, str]] = [(tree, "<module>")]
    while stack:
        node, qual = stack.pop()
        yield node, qual
        for child in child_nodes(node):
            inner: str = qual
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                inner = child.name if qual == "<module>" else f"{qual}.{child.name}"
            stack.append((child, inner))


def may_open(text: str, extra: Iterable[str] = ()) -> bool:
    """Whether the source names a driver or project constructor at all."""
    return any(name in text for name in [*_DRIVERS, *(x.rsplit(".", 1)[-1] for x in extra)])


def connection_sites(
    tree: ast.Module, extra: Iterable[str] = ()
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(sites, limitations). ``extra`` adds project constructors such as ``src.control.db.MeshDB``.

    A project class is matched by its last name, so a re-export does not hide it.
    """
    classes: dict[str, str] = {name.rsplit(".", 1)[-1]: name for name in extra}
    owned: list[tuple[ast.AST, str]] = list(_owned_nodes(tree))
    names = _Names([node for node, _ in owned], classes)
    parents: dict[int, ast.AST] = {
        id(child): node for node, _ in owned for child in child_nodes(node)
    }
    sites: list[dict[str, Any]] = []
    limits: list[dict[str, Any]] = []

    def constructor(origin: str) -> str:
        if origin in BUILT_IN:
            return origin
        return classes.get(origin.rsplit(".", 1)[-1], "") if "." in origin else ""

    for node, qual in owned:
        line: int = getattr(node, "lineno", 0)
        parent: ast.AST | None = parents.get(id(node))
        if isinstance(node, ast.ImportFrom) and _canonical(node.module or "") in _DRIVERS:
            for item in node.names:
                name: str = constructor(_canonical(f"{node.module}.{item.name}"))
                if item.name == "*":
                    limits.append({"line": line, "function": qual, "detail": "star import"})
                elif name and name.rsplit(".", 1)[-1][0].islower():
                    sites.append({"constructor": name, "line": line, "qual": qual, "ro": False})
        if not isinstance(node, ast.expr) or isinstance(getattr(node, "ctx", None), ast.Store):
            continue
        origin: str = names.origin(node)
        if origin in _DRIVERS:
            holder: ast.AST | None = parents.get(id(parent)) if parent is not None else None
            followed: bool = isinstance(parent, ast.Attribute) or (
                isinstance(parent, (ast.Assign, ast.AnnAssign, ast.NamedExpr))
                and not isinstance(holder, ast.ClassDef)  # read back as an attribute
                and all(
                    isinstance(target, ast.Name)
                    for target in (
                        parent.targets if isinstance(parent, ast.Assign) else [parent.target]
                    )
                )
            )
            if not followed and not (parent is not None and names.origin(parent)):
                limits.append({"line": line, "function": qual, "detail": f"{origin} passed on"})
            continue
        name = constructor(origin)
        if not name:
            continue
        if isinstance(node, ast.Name) and name.rsplit(".", 1)[-1][0].islower():
            continue  # reported at its import
        if name.rsplit(".", 1)[-1][0].isupper() and _is_type_position(node, parents):
            continue
        sites.append(
            {"constructor": name, "line": line, "qual": qual, "ro": _read_only(parent, node)}
        )
    return sites, limits
