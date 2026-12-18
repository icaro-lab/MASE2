"""Define and check the schemas for record values and message bodies.

A content schema is a JSON Schema in a small, closed subset that every
supported provider accepts in tool parameters. The world enforces it on every
write, whoever writes; `mase.view.tools` shows it to models. The
spec keeps the schema as data, so the evidence holds the rule it enforced.
"""

from collections.abc import Mapping, Sequence
from typing import cast

from pydantic import BaseModel

from mase.encoding import JsonValue, canonical_bytes

# Keywords the subset allows. Objects must be closed: every object lists its
# properties and sets "additionalProperties": false.
_KEYWORDS = frozenset(
    {
        "type",
        "description",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "enum",
        "const",
        "anyOf",
        "minimum",
        "maximum",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
    }
)
_TYPES = frozenset(
    {"object", "array", "string", "integer", "number", "boolean", "null"}
)
MAX_SCHEMA_BYTES = 64 * 1024
_MAX_DEPTH = 16


def schema_errors(schema: JsonValue, path: str = "schema") -> list[str]:
    """Return the paths where a content schema leaves the supported subset."""
    if path == "schema" and len(canonical_bytes(schema)) > MAX_SCHEMA_BYTES:
        return [f"{path}: larger than {MAX_SCHEMA_BYTES} bytes"]
    return _errors(schema, path, 0)


def _errors(schema: JsonValue, path: str, depth: int) -> list[str]:
    if depth > _MAX_DEPTH:
        return [f"{path}: nested deeper than {_MAX_DEPTH} levels"]
    if not isinstance(schema, dict):
        return [f"{path}: not an object"]
    errors = [f"{path}: {key}" for key in schema if key not in _KEYWORDS]
    kinds = _kinds(schema.get("type"))
    if kinds is None:
        errors.append(f"{path}: type")
    elif not kinds and not any(key in schema for key in ("enum", "const", "anyOf")):
        errors.append(f"{path}: no type")
    if "object" in (kinds or ()):
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        if not isinstance(properties, dict):
            errors.append(f"{path}.properties: not an object")
            properties = {}
        if not isinstance(required, list) or not set(map(str, required)) <= set(
            properties
        ):
            errors.append(f"{path}.required: names an undeclared property")
        if schema.get("additionalProperties") is not False:
            errors.append(f"{path}: extra properties are allowed")
        for name, item in properties.items():
            errors.extend(_errors(item, f"{path}.{name}", depth + 1))
    if "array" in (kinds or ()):
        if "items" not in schema:
            errors.append(f"{path}: array without items")
        else:
            errors.extend(_errors(schema["items"], f"{path}.items", depth + 1))
    options = schema.get("anyOf")
    if options is not None:
        if not isinstance(options, list) or not options:
            errors.append(f"{path}.anyOf: not a list of schemas")
        else:
            for index, item in enumerate(options):
                errors.extend(_errors(item, f"{path}.anyOf[{index}]", depth + 1))
    if "enum" in schema and not isinstance(schema["enum"], list):
        errors.append(f"{path}.enum: not a list")
    return errors


def _kinds(value: JsonValue) -> frozenset[str] | None:
    """Return the declared types, an empty set when absent, or None if invalid."""
    if value is None:
        return frozenset()
    names = [value] if isinstance(value, str) else value
    if not isinstance(names, list) or not names:
        return None
    if not all(isinstance(item, str) and item in _TYPES for item in names):
        return None
    return frozenset(cast(list[str], names))


def mismatch(value: JsonValue, schema: JsonValue, path: str = "value") -> str | None:
    """Return the first place where `value` breaks a valid schema, or None."""
    if not isinstance(schema, dict):
        return f"{path}: schema"
    if "const" in schema and canonical_bytes(value) != canonical_bytes(schema["const"]):
        return f"{path}: not the fixed value"
    if "enum" in schema:
        allowed = cast(list[JsonValue], schema["enum"])
        encoded = canonical_bytes(value)
        if all(canonical_bytes(item) != encoded for item in allowed):
            return f"{path}: not one of the allowed values"
    options = schema.get("anyOf")
    if isinstance(options, list):
        if all(mismatch(value, item, path) is not None for item in options):
            return f"{path}: matches no allowed shape"
    kinds = _kinds(schema.get("type")) or frozenset()
    if (
        kinds
        and _kind(value) not in kinds
        and not (_kind(value) == "integer" and "number" in kinds)
    ):
        return f"{path}: not {' or '.join(sorted(kinds))}"
    if isinstance(value, dict):
        return _object(value, schema, path)
    if isinstance(value, list):
        return _array(value, schema, path)
    if isinstance(value, str):
        return _bounded(len(value), schema, "minLength", "maxLength", path)
    if isinstance(value, int | float) and not isinstance(value, bool):
        return _bounded(value, schema, "minimum", "maximum", path)
    return None


def _kind(value: JsonValue) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


def _object(
    value: Mapping[str, JsonValue], schema: Mapping[str, JsonValue], path: str
) -> str | None:
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return None
    for name in cast(list[str], schema.get("required", [])):
        if name not in value:
            return f"{path}.{name}: missing"
    for name, item in value.items():
        if name not in properties:
            return f"{path}.{name}: not allowed"
        found = mismatch(item, properties[name], f"{path}.{name}")
        if found is not None:
            return found
    return None


def _array(
    value: Sequence[JsonValue], schema: Mapping[str, JsonValue], path: str
) -> str | None:
    found = _bounded(len(value), schema, "minItems", "maxItems", path)
    if found is not None or "items" not in schema:
        return found
    for index, item in enumerate(value):
        found = mismatch(item, schema["items"], f"{path}[{index}]")
        if found is not None:
            return found
    return None


def _bounded(
    size: float, schema: Mapping[str, JsonValue], low: str, high: str, path: str
) -> str | None:
    lower, upper = schema.get(low), schema.get(high)
    if isinstance(lower, int | float) and size < lower:
        return f"{path}: below {low} {lower}"
    if isinstance(upper, int | float) and size > upper:
        return f"{path}: above {high} {upper}"
    return None


def content_schema(model: type[BaseModel], *, nullable: bool = False) -> JsonValue:
    """Return the content schema of a closed Pydantic model.

    The model must forbid extra fields. Nested models are inlined. With
    `nullable`, null is also allowed, for example as a record's empty value.
    Raise `ValueError` when the model needs a feature outside the subset.
    """
    raw = model.model_json_schema()
    definitions = cast(dict[str, JsonValue], raw.pop("$defs", {}))
    schema: JsonValue = _inline(raw, definitions)
    if nullable:
        options: list[JsonValue] = [schema, {"type": "null"}]
        schema = {"anyOf": options}
    errors = schema_errors(schema)
    if errors:
        raise ValueError(f"The model is outside the content schema subset: {errors[0]}")
    return schema


def _inline(value: JsonValue, definitions: Mapping[str, JsonValue]) -> JsonValue:
    if isinstance(value, list):
        return [_inline(item, definitions) for item in value]
    if not isinstance(value, dict):
        return value
    reference = value.get("$ref")
    if isinstance(reference, str):
        return _inline(definitions[reference.rsplit("/", 1)[-1]], definitions)
    return {
        key: _inline(item, definitions)
        for key, item in value.items()
        if key not in {"title", "default"}
    }
