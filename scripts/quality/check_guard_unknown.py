"""GUARD-UNKNOWN: a guard that cannot tell must not answer "clear", "empty" or "allowed".

Each function in ``GUARDS`` decides whether something may happen: an approval, a closure,
an admission, a claim, a takeover, a reaper's kill. When its database, file or process
table fails, it has no answer. It then raises, or returns the refusal stated here.

In a designated function, functions nested in it included, every ``except`` body
and explicit ``db is None`` branch must end
in ``raise`` or in ``return`` of that refusal on every path. Falling through, ``continue``,
another return value, ``contextlib.suppress`` and leaving through ``finally`` are violations.

A best-effort or proven handler states why, on its ``except``/``with`` line or in the
comment block directly above it::

    # guard-unknown-ok: ProcessLookupError proves that the process is gone

A designated function that is missing, defined twice or reassigned is a coverage error:
rename it here in the same change. The check does not follow calls into helpers or
decorators, or track context manager instances stored before a ``with`` (including
stored ``suppress`` objects). It recognizes the literal missing-DB comparison,
without inferring aliases or other ways to test backing-store availability.

Only source text is read; nothing under test is imported.
Exit status: 0 clean, 1 violations, 2 coverage error (some guard was not analyzed).
"""

import argparse
import ast
import re
import sys
import tokenize
from collections.abc import Iterator, Sequence
from pathlib import Path

from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.quality.check_invented_attrs import (  # noqa: E402
    MAX_FILE_BYTES,
    MAX_REPORTED,
    MIN_REASON_WORDS,
    ROOT,
    Finding,
    Report,
    collect_aliases,
    comments_by_line,
    dotted,
    resolve,
)

MAX_GUARDS: int = 500
MARKER: re.Pattern[str] = re.compile(r"#\s*guard-unknown-ok:(?P<reason>.*)")
FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


class Guard(BaseModel):
    """``name`` is the qualified name in ``path``; ``refusal`` the expression it may
    return when it cannot tell, alone or as the first of a tuple. Without one it must
    raise."""

    path: str
    name: str
    refusal: str | None = None


def _guards(path: str, *names: str, refusal: str | None = None) -> list[Guard]:
    return [Guard(path=path, name=name, refusal=refusal) for name in names]


DB: str = "src/control/db.py"
ORCHESTRATOR: str = "src/orchestrator.py"
APPROVALS: str = "src/services/approval_service.py"
ADMISSION: str = "src/control/turn_admission.py"
GUARDS: list[Guard] = [
    # Approval
    *_guards(DB, "MeshDB.create_approval", "MeshDB.resolve_approval", "MeshDB.list_case_approvals"),
    *_guards(
        APPROVALS, "ApprovalService.request", "ApprovalService.resolve", refusal="_not_stored(e)"
    ),
    *_guards(APPROVALS, "ApprovalService.for_case"),
    *_guards(
        ORCHESTRATOR,
        "TaskOrchestrator._find_case_generation_approval",
        "TaskOrchestrator._find_case_pause_approval",
        "TaskOrchestrator._handle_dead_manager_session",
    ),
    *_guards(ORCHESTRATOR, "TaskOrchestrator._respawn_manager_managed", refusal="False"),
    # Closure
    *_guards(
        DB,
        "MeshDB._case_has_unresolved_approval",
        "MeshDB.close_case",
        "MeshDB._close_ordinary_case",
    ),
    # Admission
    *_guards(ADMISSION, "_read_marker", "session_enrollment", "session_enrollment_sync"),
    *_guards(
        DB,
        "MeshDB.enqueue_task",
        "MeshDB.record_proactive_turn",
        "MeshDB.find_open_case_for_session",
        "MeshDB.pending_for",
        "MeshDB.heartbeat_eligible",
    ),
    *_guards(
        ORCHESTRATOR,
        "TaskOrchestrator._handle_quota_paused_case",
        "TaskOrchestrator._cache_heartbeat_blocked_by_case_pause",
        refusal="True",
    ),
    *_guards(
        ORCHESTRATOR,
        "TaskOrchestrator._cache_heartbeat_quota_available",
        "TaskOrchestrator._cache_heartbeat_session_eligible",
        refusal="False",
    ),
    *_guards(DB, "MeshDB.refresh_enrollment_presence", refusal="self._any_enrolled"),
    # Ownership
    *_guards(DB, "MeshDB.claim_task", "MeshDB.claim_turn", "MeshDB.complete_turn"),
    *_guards(DB, "MeshDB.withdraw_turn", "MeshDB.operator_stop_hold"),
    *_guards(ORCHESTRATOR, "_operator_stop_held", refusal="True"),
    *_guards(ORCHESTRATOR, "TaskOrchestrator._carrier_may_hold_session", refusal="True"),
    *_guards("src/worker/job_runner.py", "try_lock", refusal="None"),
    *_guards("src/control/control_api.py", "_is_local_address", refusal="True"),
    *_guards("src/control/control_api.py", "_can_bind"),
    # Liveness and reapers
    *_guards(
        DB,
        "MeshDB.mark_driver_sessions_lost_for_node",
        "MeshDB.list_stale_claims",
        "MeshDB.list_stale_managed_children",
    ),
    *_guards(DB, "MeshDB._stale_online_claim_reason", refusal="None"),
    *_guards("src/control/agent_inbox.py", "awaits_seat_respawn"),
    *_guards("src/control/node_registry.py", "NodeRegistry._db_upsert"),
    *_guards("src/core/process_utils.py", "pid_exists", refusal="True"),
    *_guards("src/core/process_utils.py", "process_gone_proof", refusal="None"),
    *_guards("src/backends/codex_ownership.py", "_owner_process_gone", refusal="False"),
    *_guards(
        "src/worker/agent.py",
        "WorkerAgent._backend_quiescent",
        "WorkerAgent._backend_accepts_input",
        refusal="False",
    ),
]


def definitions(tree: ast.Module, name: str) -> list[ast.stmt]:
    """Every statement that binds the qualified ``name``: its definitions, and
    assignments that would replace them."""
    *scopes, last = name.split(".")
    bodies: list[list[ast.stmt]] = [tree.body]
    for scope in scopes:
        bodies = [
            node.body
            for body in bodies
            for node in statements(body)
            if isinstance(node, ast.ClassDef) and node.name == scope
        ]
    found: list[ast.stmt] = []
    for node in (n for body in bodies for n in statements(body)):
        if isinstance(node, FunctionNode | ast.ClassDef):
            if node.name == last:
                found.append(node)
        elif isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(n, ast.Name) and n.id == last for t in targets for n in ast.walk(t)):
                found.append(node)
        elif isinstance(node, ast.Import | ast.ImportFrom):
            if any((alias.asname or alias.name) == last for alias in node.names):
                found.append(node)
    if scopes:  # ``Class.name = other`` anywhere at module level
        for node in statements(tree.body):
            if isinstance(node, ast.Assign) and any(dotted(t) == name for t in node.targets):
                found.append(node)
    return found


def statements(body: Sequence[ast.stmt]) -> Iterator[ast.stmt]:
    """``body`` and what is nested in it under ``if``, ``try``, ``with`` and loops, but
    not inside functions or classes."""
    for node in body:
        yield node
        if isinstance(node, FunctionNode | ast.ClassDef):
            continue
        for field in ("body", "orelse", "finalbody"):
            yield from statements(getattr(node, field, []))
        for handler in getattr(node, "handlers", []):
            yield from statements(handler.body)
        for case in getattr(node, "cases", []):
            yield from statements(case.body)


def ends(body: Sequence[ast.stmt]) -> bool:
    """Every path through ``body`` raises or returns."""
    if not body:
        return False
    last: ast.stmt = body[-1]
    if isinstance(last, ast.Raise | ast.Return):
        return True
    if isinstance(last, ast.If):
        return ends(last.body) and ends(last.orelse)
    if isinstance(last, ast.With | ast.AsyncWith):
        return ends(last.body)
    if isinstance(last, ast.Try):
        return ends(last.finalbody) or (
            ends(last.orelse or last.body) and all(ends(h.body) for h in last.handlers)
        )
    return False


def handler_offence(body: Sequence[ast.stmt], refusal: str | None) -> str | None:
    allowed: str = f"raise or return {refusal}" if refusal else "raise"
    for node in statements(body):
        if isinstance(node, ast.Return):
            value: str = ast.unparse(node.value) if node.value else "None"
            first = node.value.elts[:1] if isinstance(node.value, ast.Tuple) else []
            if refusal is None or refusal not in (value, *map(ast.unparse, first)):
                return f"a failure returns {value[:60]}; it must {allowed}"
        elif isinstance(node, ast.Break | ast.Continue):
            return f"a failure is skipped; it must {allowed}"
    return None if ends(body) else f"a failure falls through; it must {allowed}"


def missing_db_branch(test: ast.expr) -> bool:
    return (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Is)
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value is None
        and (dotted(test.left) or "").split(".")[-1] in ("db", "_db")
    )


def stated_reason(line: int, comments: dict[int, tuple[str, bool]]) -> str | None:
    """Reason of the marker on ``line`` or in the comment block above, else ``None``."""
    lines: list[int] = [line]
    while line - 1 in comments and comments[line - 1][1]:
        line -= 1
        lines.append(line)
    for candidate in lines:
        match: re.Match[str] | None = MARKER.search(comments.get(candidate, ("", False))[0])
        if match:
            return match.group("reason").strip()
    return None


def offences(function: ast.stmt, guard: Guard, aliases: dict[str, str]) -> Iterator[Finding]:
    for node in ast.walk(function):
        message: str | None = None
        line: int = getattr(node, "lineno", 1)
        if isinstance(node, ast.ExceptHandler):
            message = handler_offence(node.body, guard.refusal)
        elif isinstance(node, ast.If) and missing_db_branch(node.test):
            message = handler_offence(node.body, guard.refusal)
        elif isinstance(node, ast.With | ast.AsyncWith):
            for item in node.items:
                call: ast.expr = item.context_expr
                origin = resolve(call.func, aliases) if isinstance(call, ast.Call) else ""
                if origin.split(".")[-1] == "suppress":
                    message = "suppress() hides a failure"
        elif isinstance(node, ast.Try | ast.TryStar) and any(
            isinstance(n, ast.Return | ast.Break | ast.Continue) for n in statements(node.finalbody)
        ):
            line = node.finalbody[0].lineno
            message = "leaving through finally hides a failure"
        if message:
            yield Finding(path=guard.path, line=line, message=f"{guard.name}: {message}")


def check_guard(
    tree: ast.Module,
    guard: Guard,
    aliases: dict[str, str],
    comments: dict[int, tuple[str, bool]],
) -> Report:
    found: list[ast.stmt] = definitions(tree, guard.name)
    if len(found) != 1 or not isinstance(found[0], FunctionNode):
        problem: str = "is not defined here" if not found else "is defined twice or reassigned"
        error = Finding(path=guard.path, line=1, message=f"guard {guard.name} {problem}")
        return Report(coverage_errors=[error])
    report: Report = Report()
    for finding in offences(found[0], guard, aliases):
        reason: str | None = stated_reason(finding.line, comments)
        if reason is not None and len(reason.split()) >= MIN_REASON_WORDS:
            continue
        if reason is not None:
            finding.message += (
                f"; the guard-unknown-ok reason needs at least {MIN_REASON_WORDS} words"
            )
        report.violations.append(finding)
    return report


def check(root: Path, guards: Sequence[Guard]) -> Report:
    report: Report = Report()
    if not guards or len(guards) > MAX_GUARDS:
        problem: str = f"{len(guards)} guards; expected 1 to {MAX_GUARDS}"
        report.coverage_errors.append(Finding(path=".", line=1, message=problem))
        return report
    for path in dict.fromkeys(guard.path for guard in guards):
        report.files += 1
        try:
            file: Path = root / path
            if file.stat().st_size > MAX_FILE_BYTES:
                raise ValueError(f"larger than {MAX_FILE_BYTES} bytes")
            source: str = file.read_text(encoding="utf-8")
            tree: ast.Module = ast.parse(source)
            aliases: dict[str, str] = collect_aliases(tree)
            comments: dict[int, tuple[str, bool]] = comments_by_line(source)
            for guard in (g for g in guards if g.path == path):
                part: Report = check_guard(tree, guard, aliases, comments)
                report.violations += part.violations
                report.coverage_errors += part.coverage_errors
        except (
            OSError,
            ValueError,
            SyntaxError,
            tokenize.TokenError,
            RecursionError,
            MemoryError,
        ) as error:
            report.coverage_errors.append(
                Finding(
                    path=path,
                    line=getattr(error, "lineno", None) or 1,
                    message=f"not analyzed: {type(error).__name__}: {str(error)[:200]}",
                )
            )
    return report


def main(argv: list[str] | None = None, guards: Sequence[Guard] = tuple(GUARDS)) -> int:
    parser: argparse.ArgumentParser = argparse.ArgumentParser(
        description=(__doc__ or "").splitlines()[0]
    )
    parser.add_argument("--root", type=Path, default=ROOT)
    args: argparse.Namespace = parser.parse_args(argv)
    report: Report = check(args.root.resolve(), guards)
    for label, findings in (
        ("COVERAGE ERROR", report.coverage_errors),
        ("VIOLATION", report.violations),
    ):
        for finding in findings[:MAX_REPORTED]:
            print(f"{label} GUARD-UNKNOWN {finding.render()}")
        if len(findings) > MAX_REPORTED:
            print(f"{label} ... {len(findings) - MAX_REPORTED} more not shown")
    print(
        f"GUARD-UNKNOWN: {len(guards)} guards, {len(report.violations)} violations, "
        f"{len(report.coverage_errors)} coverage errors"
    )
    if report.coverage_errors:
        return 2
    return 1 if report.violations else 0


if __name__ == "__main__":
    sys.exit(main())
