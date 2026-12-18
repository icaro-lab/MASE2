"""Validate JSON values and encode them with RFC 8785."""

import hashlib
import json
import math
from typing import NoReturn, cast

from pydantic import JsonValue as JsonValue

MAX_INTEGER = 2**53 - 1
MAX_DEPTH = 64
DEFAULT_MAX_BYTES = 1_048_576


class InvalidJSON(ValueError):
    """Report JSON input that the caller must correct before retrying."""


def _validate_string(value: str) -> None:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise InvalidJSON("JSON strings must contain valid Unicode.") from exc


def _validate(value: object, depth: int = 0) -> bool:
    """Validate a JSON value. Return whether it has no float and no high key.

    Python sorts object keys by code point and RFC 8785 by UTF-16 code unit.
    The two orders differ only for characters from U+D800 upward. Without
    such keys and without floats, the standard encoder gives RFC 8785 bytes.
    The exact built-in types take a fast path; other values take `_general`.
    """
    if type(value) is str:
        # An ASCII string cannot hold a lone surrogate.
        if not value.isascii():
            _validate_string(value)
        return True
    if type(value) is int:
        if abs(value) > MAX_INTEGER:
            raise InvalidJSON("JSON integer exceeds the safe integer range.")
        return True
    if type(value) is dict:
        if depth >= MAX_DEPTH:
            raise InvalidJSON("JSON nesting exceeds 64 containers.")
        plain = True
        for key, child in cast(dict[object, object], value).items():
            if type(key) is not str or not key.isascii():
                plain = _validate_key(key) and plain
            plain = _validate(child, depth + 1) and plain
        return plain
    if type(value) is list:
        if depth >= MAX_DEPTH:
            raise InvalidJSON("JSON nesting exceeds 64 containers.")
        plain = True
        for child in cast(list[object], value):
            plain = _validate(child, depth + 1) and plain
        return plain
    if value is None or type(value) is bool:
        return True
    return _general(value, depth)


def _validate_key(key: object) -> bool:
    """Validate an object key. Return whether it sorts the same in both orders."""
    if not isinstance(key, str):
        raise InvalidJSON("JSON object keys must be strings.")
    _validate_string(key)
    return not key or max(key) < _UTF16_ORDER_LIMIT


def _general(value: object, depth: int) -> bool:
    """Validate a float or a subclass of a JSON type, as `_validate` does."""
    if isinstance(value, bool):
        return True
    if isinstance(value, str):
        _validate_string(value)
        return True
    if isinstance(value, int):
        if abs(value) > MAX_INTEGER:
            raise InvalidJSON("JSON integer exceeds the safe integer range.")
        return True
    if isinstance(value, float):
        if not math.isfinite(value):
            raise InvalidJSON("JSON numbers must be finite.")
        if value.is_integer() and abs(value) > MAX_INTEGER:
            raise InvalidJSON("Integral JSON number exceeds the safe integer range.")
        return False
    if depth >= MAX_DEPTH:
        raise InvalidJSON("JSON nesting exceeds 64 containers.")
    plain = True
    if isinstance(value, list):
        for child in cast(list[object], value):
            plain = _validate(child, depth + 1) and plain
        return plain
    if isinstance(value, dict):
        for key, child in cast(dict[object, object], value).items():
            plain = _validate_key(key) and plain
            plain = _validate(child, depth + 1) and plain
        return plain
    raise InvalidJSON("Value has an unsupported JSON type.")


# From this character on, code point order and UTF-16 order can differ.
_UTF16_ORDER_LIMIT = "\ud800"


def canonical_bytes(value: object) -> bytes:
    """Return RFC 8785 bytes for a JSON-compatible value.

    Accept dictionaries, lists, strings, bounded finite floats, safe integers, booleans,
    and None. Integral floats must fit the safe integer range. Preserve array order
    and Unicode code points. Limit nesting to 64 containers. Raise InvalidJSON for
    unsupported values.
    """
    if _validate(value):
        # Equal to RFC 8785 for these values, and much faster; see `_validate`.
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    return _canonical(value).encode("utf-8")


def _canonical(value: object) -> str:
    """Encode a validated value with floats or high keys by RFC 8785."""
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if value is None or isinstance(value, bool):
        return "null" if value is None else "true" if value else "false"
    if isinstance(value, int):
        return str(int(value))
    if isinstance(value, float):
        return _number(value)
    if isinstance(value, list):
        return (
            "[" + ",".join(_canonical(item) for item in cast(list[object], value)) + "]"
        )
    items = cast(dict[str, object], value)
    # RFC 8785 orders keys by their UTF-16 code units.
    keys = sorted(items, key=lambda key: key.encode("utf-16-be"))
    return (
        "{"
        + ",".join(
            json.dumps(key, ensure_ascii=False) + ":" + _canonical(items[key])
            for key in keys
        )
        + "}"
    )


def _number(value: float) -> str:
    """Format a finite float as ECMAScript Number::toString, as RFC 8785 does.

    Python's `repr` gives the shortest digits that round-trip, the same digits
    that ECMAScript chooses; only the layout differs.
    """
    if value == 0:
        return "0"
    if value < 0:
        return "-" + _number(-value)
    mantissa, _, exponent = repr(value).partition("e")
    whole, _, fraction = mantissa.partition(".")
    digits = (whole + fraction).lstrip("0")
    # Position of the decimal point relative to the first significant digit.
    point = len(whole) + int(exponent or 0) - (len(whole + fraction) - len(digits))
    digits = digits.rstrip("0")
    count = len(digits)
    if count <= point <= 21:
        return digits + "0" * (point - count)
    if 0 < point <= 21:
        return digits[:point] + "." + digits[point:]
    if -6 < point <= 0:
        return "0." + "0" * -point + digits
    sign = "+" if point - 1 >= 0 else "-"
    tail = "." + digits[1:] if count > 1 else ""
    return f"{digits[0]}{tail}e{sign}{abs(point - 1)}"


def digest(value: object) -> str:
    """Return the lowercase SHA-256 hex digest of canonical JSON bytes."""
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def _object_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise InvalidJSON("JSON object contains a duplicate key.")
        result[key] = value
    return result


def _reject_constant(value: str) -> NoReturn:
    raise InvalidJSON("JSON numbers must be finite.")


def _parse_integer(value: str) -> int:
    # Check length before conversion to bound work for oversized integer tokens.
    digits = value.removeprefix("-")
    if len(digits) > 16:
        raise InvalidJSON("JSON integer exceeds the safe integer range.")
    result = int(value)
    if abs(result) > MAX_INTEGER:
        raise InvalidJSON("JSON integer exceeds the safe integer range.")
    return result


def load_stored(raw: bytes) -> JsonValue:
    """Parse JSON that MASE wrote itself with `canonical_bytes`.

    The working database holds only such bytes. They were validated when they
    were encoded, so this reader does not validate them again. Use
    `parse_json` for every other input.
    """
    return cast(JsonValue, json.loads(raw))


def parse_json(raw: str | bytes, *, max_bytes: int = DEFAULT_MAX_BYTES) -> JsonValue:
    """Parse bounded UTF-8 JSON and reject invalid values and duplicate keys.

    Count input size in UTF-8 bytes and limit nesting to 64 containers.
    Raise InvalidJSON for rejected input. Raise ValueError for an invalid limit.
    """
    if isinstance(max_bytes, bool) or max_bytes < 1:
        raise ValueError("max_bytes must be a positive integer.")
    if len(raw) > max_bytes:
        raise InvalidJSON("JSON input exceeds the byte limit.")
    try:
        encoded = raw.encode("utf-8") if isinstance(raw, str) else raw
        if len(encoded) > max_bytes:
            raise InvalidJSON("JSON input exceeds the byte limit.")
        text = encoded.decode("utf-8")
    except UnicodeError as exc:
        raise InvalidJSON("JSON input must use valid UTF-8.") from exc
    try:
        value: object = json.loads(
            text,
            object_pairs_hook=_object_pairs,
            parse_constant=_reject_constant,
            parse_int=_parse_integer,
        )
    except json.JSONDecodeError as exc:
        raise InvalidJSON("JSON input has invalid syntax.") from exc
    except RecursionError as exc:
        # The C decoder bounds recursion; the validation below enforces 64 levels.
        raise InvalidJSON("JSON nesting exceeds 64 containers.") from exc
    _validate(value)
    # Validation above establishes the recursive JSON type.
    return cast(JsonValue, value)
