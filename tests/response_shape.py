"""Compare a decoded JSON body with the Pydantic model that declares it.

Pydantic alone drops undeclared keys and fills absent defaulted fields, so both
are compared by key first. Types are then validated strictly.

Not covered: the contents of values declared as ``Any``, bare ``dict`` or a model
with ``extra="allow"``. Those declare that any content is acceptable.
"""

import json
import types
from typing import Annotated, Any, Union, get_args, get_origin

from pydantic import BaseModel, TypeAdapter, ValidationError

MAX_BODY_BYTES: int = 2_000_000
MAX_DEPTH: int = 20
MAX_PROBLEMS: int = 50


class CoverageError(Exception):
    """The body could not be compared at all. Not a contract mismatch."""


def _keys(annotation: Any, value: Any, path: str, depth: int) -> list[str]:
    if depth > MAX_DEPTH:
        raise CoverageError(f"{path}: nested deeper than {MAX_DEPTH}")
    origin: Any = get_origin(annotation)
    if origin is Annotated:
        return _keys(get_args(annotation)[0], value, path, depth)
    if origin in (Union, types.UnionType):
        options: list[list[str]] = [
            _keys(option, value, path, depth)
            for option in get_args(annotation)
            if option is not type(None) and _same_container(option, value)
        ]
        return min(options, key=len) if options else []
    if origin is list and isinstance(value, list):
        (item_type,) = get_args(annotation) or (Any,)
        return _collect(
            (item_type, item, f"{path}[{index}]", depth + 1) for index, item in enumerate(value)
        )
    if origin is dict and isinstance(value, dict):
        item_type = (get_args(annotation) or (str, Any))[1]
        return _collect(
            (item_type, item, f"{path}.{key}", depth + 1) for key, item in value.items()
        )
    if not (isinstance(annotation, type) and issubclass(annotation, BaseModel)):
        return []
    if not isinstance(value, dict):
        return []
    fields: dict[str, Any] = {
        info.serialization_alias or info.alias or name: info.annotation
        for name, info in annotation.model_fields.items()
    }
    problems: list[str] = [f"missing {path}.{key}" for key in fields.keys() - value]
    if annotation.model_config.get("extra") != "allow":
        problems += [f"undeclared {path}.{key}" for key in value.keys() - fields]
    return problems + _collect(
        (fields[key], value[key], f"{path}.{key}", depth + 1)
        for key in fields.keys() & value.keys()
    )


def _collect(children: Any) -> list[str]:
    problems: list[str] = []
    for annotation, value, path, depth in children:
        problems += _keys(annotation, value, path, depth)
        if len(problems) >= MAX_PROBLEMS:
            break
    return problems


def _same_container(annotation: Any, value: Any) -> bool:
    target: Any = get_origin(annotation) or annotation
    if target is Annotated:
        return _same_container(get_args(annotation)[0], value)
    if isinstance(value, dict):
        return target is dict or (isinstance(target, type) and issubclass(target, BaseModel))
    return isinstance(value, list) and target is list


def shape_problems(annotation: Any, body: bytes) -> list[str]:
    """Every way ``body`` disagrees with ``annotation``, sorted and bounded."""
    if len(body) > MAX_BODY_BYTES:
        raise CoverageError(f"body larger than {MAX_BODY_BYTES} bytes")
    try:
        value: Any = json.loads(body)
    except (ValueError, RecursionError) as error:
        raise CoverageError(f"body is not JSON: {type(error).__name__}") from error
    problems: list[str] = _keys(annotation, value, "$", 0)
    try:
        TypeAdapter(annotation).validate_json(body, strict=True)
    except ValidationError as error:
        problems += [
            f"invalid $.{'.'.join(str(part) for part in item['loc'])}: {item['type']}"
            for item in error.errors()
            if item["type"] != "missing"
        ]
    return sorted(problems)[:MAX_PROBLEMS]
