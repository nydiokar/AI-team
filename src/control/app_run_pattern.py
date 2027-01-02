"""The schema keyword ``pattern`` of an app run (#475), on Rust's regex engine.

Python's ``re`` backtracks and can hang, so a caller's pattern never reaches it. The
Rust engine is linear in the string, but its time also grows with the compiled
pattern, and a match cannot be interrupted. So three sizes are bounded: the pattern,
what its counted repetitions expand to, and the string it is matched against.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Annotated

from pydantic import ConfigDict, StringConstraints, TypeAdapter, ValidationError
from pydantic_core import SchemaError

MAX_PATTERN_CHARS = 256
# Atoms after counted repetitions are expanded.
MAX_PATTERN_ATOMS = 1_000
# A longer string does not pass a ``pattern``.
MAX_PATTERN_STRING_CHARS = 10_000
# Distinct patterns of one schema.
MAX_PATTERNS = 32

# Our own expression, over at most MAX_PATTERN_CHARS.
_COUNTED = re.compile(r"\{(\d{1,6})(?:,(\d{0,6}))?\}")


class PatternRefused(ValueError):
    """Why a pattern is not accepted."""


def _escape_end(pattern: str, start: int) -> int:
    """The index after the escape that begins at ``start``."""
    end = start + 2
    if pattern[start + 1 : end] in ("p", "P", "x", "u", "U", "b") and pattern[end : end + 1] == "{":
        closing = pattern.find("}", end)
        return len(pattern) if closing < 0 else closing + 1
    return end


def _class_end(pattern: str, start: int) -> int:
    """The index after the (possibly nested) class that begins at ``start``."""
    depth = 0
    at = start
    while at < len(pattern):
        char = pattern[at]
        if char == "\\":
            at = _escape_end(pattern, at)
            continue
        if char == "[":
            depth += 1
            at += 1
            if pattern[at : at + 1] == "^":
                at += 1
            if pattern[at : at + 1] == "]":  # a literal when it comes first
                at += 1
            continue
        at += 1
        if char == "]":
            depth -= 1
            if not depth:
                break
    return at


def _expanded_atoms(pattern: str) -> int:
    """How many atoms the pattern has once ``{m,n}`` is written out. Anything this
    cannot read for certain is refused, so that it never reads too small."""
    groups: list[int] = []
    total = 0  # atoms of the innermost open group
    last = 0  # atoms of what a following {m,n} repeats
    at = 0
    while at < len(pattern):
        char = pattern[at]
        if char == "{":
            counted = _COUNTED.match(pattern, at)
            if counted is None:
                raise PatternRefused("write a literal '{' as '\\{'")
            times = max(1, int(counted[1]), int(counted[2] or 0))
            total += last * (times - 1)
            last *= times
            at = counted.end()
        elif char == "(":
            groups.append(total)
            total = last = 0
            at += 1
            if pattern[at : at + 1] == "?":
                # Flags and group names; none of it is matched text.
                end = at + 1
                if pattern[end : end + 1] == "P" or pattern[end : end + 1] == "<":
                    end = pattern.find(">", end) + 1 or len(pattern)
                else:
                    while end < len(pattern) and pattern[end] not in ":)":
                        if pattern[end] == "x":
                            raise PatternRefused("the x flag is not supported")
                        end += 1
                    end += pattern[end : end + 1] == ":"
                at = end
        elif char == ")":
            if not groups:
                raise PatternRefused("unbalanced parenthesis")
            last = total
            total = groups.pop() + last
            at += 1
        elif char in "*+?|":
            at += 1
        else:
            if char == "\\":
                at = _escape_end(pattern, at)
            elif char == "[":
                at = _class_end(pattern, at)
            else:
                at += 1
            total += 1
            last = 1
        if total > MAX_PATTERN_ATOMS:
            raise PatternRefused(f"repetitions expand past {MAX_PATTERN_ATOMS} parts")
    return total + sum(groups)


def compile_pattern(pattern: str) -> Callable[[str], bool]:
    """``matches(text)``: an unanchored search, as the schema keyword means it.
    Raises :class:`PatternRefused` for a pattern that is too large or that the
    engine cannot build (look-around, back-references)."""
    if len(pattern) > MAX_PATTERN_CHARS:
        raise PatternRefused(f"longer than {MAX_PATTERN_CHARS} characters")
    _expanded_atoms(pattern)
    try:
        adapter = TypeAdapter(
            Annotated[str, StringConstraints(pattern=pattern)],
            config=ConfigDict(regex_engine="rust-regex"),
        )
    except (SchemaError, UnicodeError) as exc:
        raise PatternRefused("the linear-time engine cannot build it") from exc

    def matches(text: str) -> bool:
        if len(text) > MAX_PATTERN_STRING_CHARS:
            return False
        try:
            adapter.validate_python(text)
        except ValidationError:
            return False
        return True

    return matches
