"""ASYNC-BLOCKING: async code under ``src/`` does not call the store on the event loop.

A finding is a direct call, inside an ``async def``, on a synchronous store receiver
(``RECEIVERS``, ``get_db()``, ``_db()`` or a local alias of one) or of a function that
reads or writes the store itself (``WRAPPERS``, and a local ``def`` that does either).
Passing the callable to a thread is not a call: ``asyncio.to_thread(db.get_task, key)``
and ``asyncio.to_thread(lambda: db.get_task(key))`` are clean.

The calls that already exist are listed one per line, as ``(file, function, call)``, in
``async_blocking_baseline.py``: a Python file, so that the ownership gate reads the names
in it as data. It is parsed, not imported. A new call fails, and so does an entry whose call is
gone (remove it with ``--reduce``). With ``--base`` the baseline may not exceed the one
of that revision.

Limits: a receiver under another name (a parameter such as ``ledger``, a container
element), an alias bound by tuple unpacking, ``or``, ``for`` or ``with``, an attribute alias
kept on an object, and a store-calling function that is not in ``WRAPPERS`` are not seen. An object that only happens to be called ``db`` or
``store`` is. Synchronous functions run on the loop by callbacks are not analyzed.

Only source text is read; nothing under test is imported.
Exit status: 0 clean, 1 violations, 2 coverage error (some input was not analyzed).
"""

import argparse
import ast
import json
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.quality.check_invented_attrs import (  # noqa: E402
    MAX_FILE_BYTES,
    MAX_FILES,
    MAX_REPORTED,
    ROOT,
    Finding,
    Report,
    dotted,
)

BASELINE = Path("scripts/quality/async_blocking_baseline.py")
HEADER: str = (
    '''"""Blocking store calls that existed when ASYNC-BLOCKING landed. It only shrinks:
python scripts/quality/check_async_blocking.py --reduce"""'''
    "\n\n# fmt: off\nENTRIES: list[tuple[str, str, str]] = [\n"
)
SCOPE: str = "src"
# The last name of the object a method is called on.
RECEIVERS: frozenset[str] = frozenset(
    {
        "db",
        "_db",
        "mesh_db",
        "operator_db",
        "store",
        "session_store",
        "session_service",
        "approval_service",
    }
)
# Calls that return a store receiver.
OPENERS: frozenset[str] = frozenset({"get_db", "_db"})
# Synchronous functions that use the store: calling one is calling the store.
WRAPPERS: frozenset[str] = frozenset(
    {
        "_find_case_generation_approval",
        "_find_case_pause_approval",
        "_operator_stop_held",
        "_recommended_resume_mode",
        "_record_quota_pause",
        "_record_transient_pause",
        "_session_for_turn",
        "_session_payload",
        "case_resume_state",
        "estimate_case_resume_cost",
        "quota_window_state",
        "session_enrollment_sync",
        "set_queue_paused_sync",
    }
)
FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef
type Key = tuple[str, str, str]


def last_name(node: ast.expr) -> str:
    return (dotted(node) or "").rsplit(".", 1)[-1]


def own_nodes(function: ast.AST) -> Iterator[ast.AST]:
    """The nodes that run as part of ``function``: not those of a nested def, lambda or
    class, which run when something calls them."""
    pending: list[ast.AST] = list(ast.iter_child_nodes(function))
    while pending:
        node: ast.AST = pending.pop()
        if isinstance(node, FunctionNode | ast.Lambda | ast.ClassDef):
            continue
        yield node
        pending.extend(ast.iter_child_nodes(node))


def bindings(function: FunctionNode) -> list[tuple[str, ast.expr]]:
    """``(name, value)`` for each plain, annotated and ``:=`` assignment, in order."""
    found: list[tuple[int, int, str, ast.expr]] = []
    for node in own_nodes(function):
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign | ast.NamedExpr):
            targets = [node.target]
        else:
            continue
        if node.value is None:  # an annotation alone binds nothing
            continue
        found += [
            (node.lineno, node.col_offset, t.id, node.value)
            for t in targets
            if isinstance(t, ast.Name)
        ]
    return [(name, value) for _, _, name, value in sorted(found, key=lambda f: f[:2])]


class Names:
    """What the local names of one function, and of those around it, stand for."""

    def __init__(self, receivers: set[str], calls: set[str]) -> None:
        self.receivers: set[str] = receivers  # objects whose methods use the store
        self.calls: set[str] = calls  # names whose call uses the store

    def is_receiver(self, node: ast.expr) -> bool:
        if isinstance(node, ast.IfExp):
            return self.is_receiver(node.body) or self.is_receiver(node.orelse)
        if isinstance(node, ast.Call):
            return last_name(node.func) in OPENERS
        if isinstance(node, ast.Name):
            return node.id in RECEIVERS or node.id in self.receivers
        return isinstance(node, ast.Attribute) and node.attr in RECEIVERS

    def store_call(self, call: ast.Call) -> str | None:
        func: ast.expr = call.func
        if isinstance(func, ast.Name):
            return func.id if func.id in WRAPPERS or func.id in self.calls else None
        if not isinstance(func, ast.Attribute):
            return None
        if func.attr in WRAPPERS:
            return func.attr
        if not self.is_receiver(func.value):
            return None
        owner: ast.expr = func.value
        name: str = (
            last_name(owner.func) + "()" if isinstance(owner, ast.Call) else last_name(owner)
        )
        return f"{name}.{func.attr}"

    def inside(self, function: FunctionNode) -> "Names":
        """These names plus the aliases and store-calling local defs of ``function``."""
        inner = Names(set(self.receivers), set(self.calls))
        for target, value in bindings(function):
            if inner.is_receiver(value):
                inner.receivers.add(target)
            elif isinstance(value, ast.Attribute) and (
                value.attr in WRAPPERS or inner.is_receiver(value.value)
            ):
                inner.calls.add(target)
        local: list[ast.FunctionDef] = [
            n for n in ast.walk(function) if isinstance(n, ast.FunctionDef) and n is not function
        ]
        grew: bool = True
        while grew:  # a local def may call a later one
            grew = False
            for child in local:
                if child.name not in inner.calls and any(
                    isinstance(n, ast.Call) and inner.store_call(n) for n in own_nodes(child)
                ):
                    inner.calls.add(child.name)
                    grew = True
        return inner


def scan_tree(tree: ast.Module, path: str) -> Iterator[tuple[Key, int]]:
    def visit(node: ast.AST, scope: str, names: Names) -> Iterator[tuple[Key, int]]:
        if isinstance(node, FunctionNode):
            scope = f"{scope}.{node.name}" if scope else node.name
            names = names.inside(node)
        elif isinstance(node, ast.ClassDef):
            scope = f"{scope}.{node.name}" if scope else node.name
        if isinstance(node, ast.AsyncFunctionDef):
            body = list(own_nodes(node))
            awaited: set[ast.AST] = {n.value for n in body if isinstance(n, ast.Await)}
            for call in body:
                if isinstance(call, ast.Call) and call not in awaited:
                    found: str | None = names.store_call(call)
                    if found:
                        yield (path, scope, found), call.lineno
        for child in ast.iter_child_nodes(node):
            yield from visit(child, scope, names)

    yield from visit(tree, "", Names(set(), set()))


def scan(root: Path) -> tuple[dict[Key, list[int]], Report]:
    found: dict[Key, list[int]] = {}
    report = Report()
    for file in sorted((root / SCOPE).rglob("*.py")):
        relative: str = file.relative_to(root).as_posix()
        if report.files >= MAX_FILES:
            report.coverage_errors.append(
                Finding(path=relative, line=1, message=f"stopped at {MAX_FILES} files")
            )
            break
        report.files += 1
        try:
            if file.stat().st_size > MAX_FILE_BYTES:
                raise ValueError(f"larger than {MAX_FILE_BYTES} bytes")
            tree = ast.parse(file.read_text(encoding="utf-8"))
            for key, line in scan_tree(tree, relative):
                found.setdefault(key, []).append(line)
        except (OSError, ValueError, SyntaxError, RecursionError, MemoryError) as error:
            report.coverage_errors.append(
                Finding(
                    path=relative,
                    line=getattr(error, "lineno", None) or 1,
                    message=f"not analyzed: {type(error).__name__}: {str(error)[:200]}",
                )
            )
    if not report.files:
        report.coverage_errors.append(Finding(path=SCOPE, line=1, message="no Python files"))
    return found, report


def load_baseline(source: str) -> Counter[Key]:
    """The entries of a baseline file; ``ValueError`` when it does not hold them."""
    for node in ast.parse(source).body:
        if isinstance(node, ast.AnnAssign) and dotted(node.target) == "ENTRIES" and node.value:
            entries = ast.literal_eval(node.value)
            if isinstance(entries, list) and all(
                isinstance(e, tuple) and len(e) == 3 and all(isinstance(v, str) for v in e)
                for e in entries
            ):
                return Counter(entries)
    raise ValueError("no ENTRIES list of (file, function, call)")


def revision_baseline(root: Path, base: str) -> Counter[Key] | None:
    """The baseline of ``base``; None when that revision has none (the change that
    introduces it)."""

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(root), *args], text=True, stderr=subprocess.PIPE, timeout=30
        )

    if not git("ls-tree", "--name-only", base, "--", BASELINE.as_posix()).strip():
        return None
    return load_baseline(git("show", f"{base}:{BASELINE.as_posix()}"))


def render_baseline(entries: Counter[Key]) -> str:
    lines: str = "".join(
        f"    ({', '.join(json.dumps(part) for part in key)}),\n"
        for key in sorted(entries.elements())
    )
    return f"{HEADER}{lines}]\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--base", help="trusted base commit supplied by CI")
    parser.add_argument("--reduce", action="store_true", help="remove resolved entries locally")
    args = parser.parse_args(argv)
    if args.reduce and args.base:
        parser.error("--reduce is a local action; it does not take --base")
    root: Path = args.root.resolve()

    found, report = scan(root)
    current: Counter[Key] = Counter({key: len(lines) for key, lines in found.items()})
    allowed: Counter[Key] = Counter()
    trusted: Counter[Key] | None = None
    try:
        allowed = load_baseline((root / BASELINE).read_text(encoding="utf-8"))
        if args.base:
            trusted = revision_baseline(root, args.base)
    except (OSError, ValueError, SyntaxError, subprocess.SubprocessError) as error:
        report.coverage_errors.append(
            Finding(path=BASELINE.as_posix(), line=1, message=f"not read: {str(error)[:200]}")
        )

    new: Counter[Key] = current - allowed
    resolved: Counter[Key] = allowed - current
    added: Counter[Key] = allowed - trusted if trusted is not None else Counter()
    for key in sorted(new):
        path, function, call = key
        for line in sorted(found[key])[allowed[key] :]:
            report.violations.append(
                Finding(path=path, line=line, message=f"{function}: {call} on the event loop")
            )
    for (path, function, call), count in sorted(added.items()):
        message = f"{function}: unauthorized baseline addition ({count} x {call})"
        report.violations.append(Finding(path=path, line=1, message=message))
    if not report.coverage_errors:
        for (path, function, call), count in sorted(resolved.items()):
            if not args.reduce:
                message = f"{function}: {count} x {call} is gone; run --reduce"
                report.violations.append(Finding(path=path, line=1, message=message))
        if args.reduce and not new:
            (root / BASELINE).write_text(render_baseline(current & allowed), encoding="utf-8")

    for label, findings in (
        ("COVERAGE ERROR", report.coverage_errors),
        ("VIOLATION", report.violations),
    ):
        for finding in findings[:MAX_REPORTED]:
            print(f"{label} ASYNC-BLOCKING {finding.render()}")
        if len(findings) > MAX_REPORTED:
            print(f"{label} ... {len(findings) - MAX_REPORTED} more not shown")
    print(
        f"ASYNC-BLOCKING: {report.files} files, {current.total()} calls, "
        f"{(current & allowed).total()} in the baseline, {len(report.violations)} violations, "
        f"{len(report.coverage_errors)} coverage errors"
    )
    if report.coverage_errors:
        return 2
    return 1 if report.violations else 0


if __name__ == "__main__":
    sys.exit(main())
