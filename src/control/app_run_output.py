"""Check what an app run produced (#475): the stored schema and the served model.

Validation runs on the gateway, in the effects consumer's thread, so it must end
quickly for every schema that admission accepts. ``jsonschema`` puts ``repr`` of the
whole instance into each failing branch of ``anyOf``/``oneOf``, and compares every
pair for ``uniqueItems``. So the instance gets a short ``repr``, ``uniqueItems`` is
replaced by a linear check, ``pattern`` runs on a linear-time engine
(``app_run_pattern``), and a deadline is read before every keyword.
"""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import Callable, Iterator
from typing import Any

from jsonschema import Draft7Validator, ValidationError
from jsonschema.validators import extend

from src.control.app_run_pattern import compile_pattern
from src.control.app_runs import validation_schema

# The longest one output is validated; past it the output counts as invalid.
VALIDATE_SEC = 2.0


class _TooSlow(Exception):
    pass


class _Dict(dict[str, Any]):
    def __repr__(self) -> str:
        return "<object>"


class _List(list[Any]):
    def __repr__(self) -> str:
        return "<array>"


class _Str(str):
    def __repr__(self) -> str:
        return "<string>"


def _quiet(value: Any) -> Any:
    if isinstance(value, dict):
        return _Dict((_Str(k), _quiet(v)) for k, v in value.items())
    if isinstance(value, list):
        return _List(_quiet(v) for v in value)
    return _Str(value) if isinstance(value, str) else value


def _canonical(value: Any) -> str:
    """Equal JSON values give equal text: 1 and 1.0 are equal, 1 and true are not."""

    def plain(item: Any) -> Any:
        if isinstance(item, float) and item.is_integer():
            return int(item)
        if isinstance(item, dict):
            return {k: plain(v) for k, v in item.items()}
        if isinstance(item, list):
            return [plain(v) for v in item]
        return item

    return json.dumps(plain(value), sort_keys=True)


def _unique_items(
    validator: Any, unique: Any, instance: Any, schema: Any
) -> Iterator[ValidationError]:
    if unique and isinstance(instance, list):
        if len({_canonical(item) for item in instance}) != len(instance):
            yield ValidationError("array items are not unique")


def _is_valid(output: Any, schema: dict[str, Any], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    built: dict[str, Callable[[str], bool]] = {}

    def _pattern(
        validator: Any, pattern: str, instance: Any, parent: Any
    ) -> Iterator[ValidationError]:
        if isinstance(instance, str):
            if (matches := built.get(pattern)) is None:
                matches = built[pattern] = compile_pattern(pattern)
            if not matches(instance):
                yield ValidationError("does not match the pattern")

    def timed(keyword: Any) -> Any:
        def check(validator: Any, value: Any, instance: Any, parent: Any) -> Any:
            if time.monotonic() > deadline:
                raise _TooSlow
            return keyword(validator, value, instance, parent)

        return check

    keywords = dict(Draft7Validator.VALIDATORS)
    keywords["uniqueItems"] = _unique_items
    keywords["pattern"] = _pattern
    bounded = extend(Draft7Validator, {name: timed(fn) for name, fn in keywords.items()})
    return bounded(validation_schema(schema)).is_valid(_quiet(output))


def valid_output(
    stored: str, schema: dict[str, Any] | None, *, seconds: float = VALIDATE_SEC
) -> bool:
    """Whether the stored output JSON is what the request asked for: text without a
    schema, else a value that satisfies it. Any failure to decide is a no."""
    valid = False
    with contextlib.suppress(Exception):  # too slow, too deep or unresolvable
        output = json.loads(stored)
        valid = isinstance(output, str) if schema is None else _is_valid(output, schema, seconds)
    return valid


def served_model_matches(backend: str, requested: str, served: str) -> bool:
    """Claude requests are catalog aliases and the engine reports the full id of that
    family; Codex reports the requested name."""
    if served == requested:
        return True
    return backend == "claude" and served.startswith(f"claude-{requested}-")
