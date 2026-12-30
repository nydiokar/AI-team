"""TEST-NO-INVENTED-ATTR: a test must not create the production wiring it claims to check.

``monkeypatch.setattr/delattr(..., raising=False)`` and ``mock.patch(..., create=True)``
succeed when the attribute does not exist, so a test can pass against code that would
raise ``NameError`` or ``AttributeError`` in production.

A call that really needs this (for example an attribute that only exists on one
platform) states why, on a line of the call or in the comment block directly above it::

    # invented-attr-ok: signal.SIGKILL does not exist on Windows

``delenv`` and ``delitem`` are not checked: they remove keys and cannot create wiring.

Only source text is read; nothing under test is imported.
Exit status: 0 clean, 1 violations, 2 coverage error (some input was not analyzed).
"""

import argparse
import ast
import io
import re
import sys
import tokenize
from collections.abc import Iterator
from pathlib import Path

from pydantic import BaseModel

ROOT: Path = Path(__file__).resolve().parents[2]
DEFAULT_SCOPES: tuple[str, ...] = ("tests", "agents/skills")
MAX_FILE_BYTES: int = 2 * 1024 * 1024
MAX_FILES: int = 5000
MAX_REPORTED: int = 100
MARKER: re.Pattern[str] = re.compile(r"#\s*invented-attr-ok:(?P<reason>.*)")
MIN_REASON_WORDS: int = 4
# Position of ``raising`` when passed positionally to the pytest MonkeyPatch methods.
RAISING_POSITION: dict[str, int] = {"setattr": 3, "delattr": 2}
MOCK_MODULES: frozenset[str] = frozenset({"mock", "unittest.mock"})


class Finding(BaseModel):
    path: str
    line: int
    message: str

    def render(self) -> str:
        return f"{self.path}:{self.line}: {self.message}"


class Report(BaseModel):
    files: int = 0
    violations: list[Finding] = []
    coverage_errors: list[Finding] = []


def dotted(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base: str | None = dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def collect_aliases(tree: ast.Module) -> dict[str, str]:
    """Local name -> dotted origin, for imports and ``name = a.b`` rebindings.

    File-wide and order-independent on purpose: a rebound name is treated as the
    patching function everywhere, which can only report more, never less.
    """
    aliases: dict[str, str] = {}
    assigned: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for name in node.names:
                if name.asname:
                    aliases[name.asname] = name.name
        elif isinstance(node, ast.ImportFrom):
            for name in node.names:
                aliases[name.asname or name.name] = f"{node.module or ''}.{name.name}"
        elif isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
            origin: str | None = dotted(node.value)
            targets: list[ast.expr] = (
                node.targets if isinstance(node, ast.Assign) else [node.target]
            )
            for target in targets:
                if origin and isinstance(target, ast.Name) and target.id != origin:
                    assigned.append((target.id, origin))
    for local, origin in assigned:
        aliases.setdefault(local, origin)
    return aliases


def resolve(node: ast.expr, aliases: dict[str, str]) -> str:
    """Dotted origin of a callee, following rebinding chains a bounded number of steps."""
    name: str = dotted(node) or (f"?.{node.attr}" if isinstance(node, ast.Attribute) else "")
    for _ in range(8):
        head, separator, tail = name.partition(".")
        if head not in aliases or aliases[head] == name:
            break
        name = aliases[head] + separator + tail
    return name


def patch_kind(name: str) -> str | None:
    """``setattr``/``delattr`` for MonkeyPatch methods, ``mock`` for mock patchers."""
    parts: list[str] = name.split(".")
    if len(parts) > 1 and parts[-1] in RAISING_POSITION and parts[0] != "builtins":
        return parts[-1]
    if parts[-1] == "patch" and (len(parts) == 1 or ".".join(parts[:-1]) in MOCK_MODULES):
        return "mock"
    if parts[-1] == "patch" and parts[0] in {"mocker", "self"}:
        return "mock"
    if len(parts) > 1 and parts[-2] == "patch" and parts[-1] in {"object", "multiple"}:
        return "mock"
    return None


def keyword_value(call: ast.Call, name: str) -> ast.expr | None:
    for keyword in call.keywords:
        if keyword.arg == name:
            return keyword.value
        if keyword.arg is None and isinstance(keyword.value, ast.Dict):
            for key, value in zip(keyword.value.keys, keyword.value.values, strict=True):
                if isinstance(key, ast.Constant) and key.value == name:
                    return value
    return None


def is_literal(node: ast.expr, expected: bool) -> bool:
    return isinstance(node, ast.Constant) and node.value is expected


def offence(call: ast.Call, aliases: dict[str, str]) -> str | None:
    target: ast.expr = call.func
    positional: list[ast.expr] = call.args
    if resolve(target, aliases).split(".")[-1] == "partial" and positional:
        target, positional = positional[0], positional[1:]
    kind: str | None = patch_kind(resolve(target, aliases))
    if kind is None:
        return None
    if kind == "mock":
        create: ast.expr | None = keyword_value(call, "create")
        if create is None or is_literal(create, False):
            return None
        return "mock patch with create=True can invent the attribute it patches"
    raising: ast.expr | None = keyword_value(call, "raising")
    position: int = RAISING_POSITION[kind]
    if raising is None and len(positional) > position:
        raising = positional[position]
    if raising is None or is_literal(raising, True):
        return None
    return f"{kind} with raising=False can invent the attribute it patches"


def comments_by_line(source: str) -> dict[int, tuple[str, bool]]:
    """Line -> (comment text, comment is alone on its line). Strings are not comments."""
    found: dict[int, tuple[str, bool]] = {}
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT:
            alone: bool = not token.line[: token.start[1]].strip()
            found[token.start[0]] = (token.string, alone)
    return found


def stated_reason(call: ast.Call, comments: dict[int, tuple[str, bool]]) -> str | None:
    """Reason text of the marker attached to this call, ``None`` when unmarked."""
    lines: list[int] = list(range(call.lineno, (call.end_lineno or call.lineno) + 1))
    above: int = call.lineno - 1
    while above in comments and comments[above][1]:
        lines.append(above)
        above -= 1
    for line in lines:
        match: re.Match[str] | None = MARKER.search(comments.get(line, ("", False))[0])
        if match:
            return match.group("reason").strip()
    return None


def check_source(source: str, path: str) -> list[Finding]:
    tree: ast.Module = ast.parse(source)
    aliases: dict[str, str] = collect_aliases(tree)
    comments: dict[int, tuple[str, bool]] = comments_by_line(source)
    findings: list[Finding] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        message: str | None = offence(node, aliases)
        if message is None:
            continue
        reason: str | None = stated_reason(node, comments)
        if reason is not None and len(reason.split()) >= MIN_REASON_WORDS:
            continue
        if reason is not None:
            message += f"; the invented-attr-ok reason needs at least {MIN_REASON_WORDS} words"
        findings.append(Finding(path=path, line=node.lineno, message=message))
    return sorted(findings, key=lambda finding: finding.line)


def python_files(scope: Path) -> Iterator[Path]:
    if scope.is_file():
        yield scope
        return
    yield from (p for p in sorted(scope.rglob("*.py")) if "__pycache__" not in p.parts)


def check(root: Path, scopes: tuple[str, ...]) -> Report:
    report: Report = Report()
    for scope in scopes:
        files: Iterator[Path] = python_files(root / scope)
        matched: int = 0
        for file in files:
            matched += 1
            relative: str = file.relative_to(root).as_posix()
            if report.files >= MAX_FILES:
                report.coverage_errors.append(
                    Finding(path=relative, line=1, message=f"stopped at {MAX_FILES} files")
                )
                return report
            report.files += 1
            try:
                if file.stat().st_size > MAX_FILE_BYTES:
                    raise ValueError(f"larger than {MAX_FILE_BYTES} bytes")
                report.violations += check_source(file.read_text(encoding="utf-8"), relative)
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
                        path=relative,
                        line=getattr(error, "lineno", None) or 1,
                        message=f"not analyzed: {type(error).__name__}: {str(error)[:200]}",
                    )
                )
        if not matched:
            report.coverage_errors.append(
                Finding(path=scope, line=1, message="scope matched no Python files")
            )
    return report


def main(argv: list[str] | None = None) -> int:
    parser: argparse.ArgumentParser = argparse.ArgumentParser(
        description=(__doc__ or "").splitlines()[0]
    )
    parser.add_argument("scopes", nargs="*", help="paths relative to --root")
    parser.add_argument("--root", type=Path, default=ROOT)
    args: argparse.Namespace = parser.parse_args(argv)
    report: Report = check(args.root.resolve(), tuple(args.scopes) or DEFAULT_SCOPES)
    for label, findings in (
        ("COVERAGE ERROR", report.coverage_errors),
        ("VIOLATION", report.violations),
    ):
        for finding in findings[:MAX_REPORTED]:
            print(f"{label} TEST-NO-INVENTED-ATTR {finding.render()}")
        if len(findings) > MAX_REPORTED:
            print(f"{label} ... {len(findings) - MAX_REPORTED} more not shown")
    print(
        f"TEST-NO-INVENTED-ATTR: {report.files} files, {len(report.violations)} violations, "
        f"{len(report.coverage_errors)} coverage errors"
    )
    if report.coverage_errors:
        return 2
    return 1 if report.violations else 0


if __name__ == "__main__":
    sys.exit(main())
