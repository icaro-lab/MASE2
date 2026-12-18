"""Decode bounded provider JSON and locate numbers outside MASE's range."""

import json
import math
from dataclasses import dataclass, field
from typing import NoReturn, cast

from mase.capacity import MAX_PROVIDER_BODY_BYTES
from mase.encoding import MAX_DEPTH, MAX_INTEGER, InvalidJSON, JsonValue


@dataclass(frozen=True, slots=True)
class _UnsupportedNumber:
    pass


_UNSUPPORTED_NUMBER = _UnsupportedNumber()
type _Decoded = (
    dict[str, _Decoded]
    | list[_Decoded]
    | str
    | int
    | float
    | bool
    | _UnsupportedNumber
    | None
)

# Unknown field names can contain provider content. Their numeric issues
# identify the nearest known container, whose path contains fixed words only.
_PATH_KEYS = frozenset(
    {
        "status",
        "error",
        "metadata",
        "incomplete_details",
        "reason",
        "usage",
        "output_tokens_details",
        "reasoning_tokens",
        "output",
        "type",
        "id",
        "format",
        "content",
        "summary",
        "text",
        "encrypted_content",
    }
)


def _integer(token: str) -> int | _UnsupportedNumber:
    if len(token.removeprefix("-")) > 16:
        return _UNSUPPORTED_NUMBER
    value = int(token)
    return value if abs(value) <= MAX_INTEGER else _UNSUPPORTED_NUMBER


def _float(token: str) -> float | _UnsupportedNumber:
    value = float(token)
    if not math.isfinite(value) or (value.is_integer() and abs(value) > MAX_INTEGER):
        return _UNSUPPORTED_NUMBER
    return value


def _constant(token: str) -> NoReturn:
    raise InvalidJSON("Response JSON contains an unsupported constant")


def _pairs(pairs: list[tuple[str, _Decoded]]) -> dict[str, _Decoded]:
    result: dict[str, _Decoded] = {}
    for key, value in pairs:
        if key in result:
            raise InvalidJSON("Response JSON contains a duplicate key")
        result[key] = value
    return result


def _check_text(value: str) -> None:
    try:
        value.encode("utf-8")
    except UnicodeError as error:
        raise InvalidJSON("Response JSON contains invalid Unicode") from error


@dataclass(slots=True)
class _Numbers:
    paths: dict[str, None] = field(default_factory=dict[str, None])

    def clean(
        self,
        value: _Decoded,
        path: str = "",
        depth: int = 0,
        known: bool = True,
    ) -> JsonValue:
        if isinstance(value, _UnsupportedNumber):
            self.paths[path] = None
            return None
        if isinstance(value, (dict, list)) and depth >= MAX_DEPTH:
            raise InvalidJSON("Response JSON exceeds the nesting limit")
        if isinstance(value, dict):
            result: dict[str, JsonValue] = {}
            for key, child in value.items():
                _check_text(key)
                child_known = known and key in _PATH_KEYS
                child_path = f"{path}/{key}" if child_known else path
                result[key] = self.clean(child, child_path, depth + 1, child_known)
            return result
        if isinstance(value, list):
            return [
                self.clean(
                    child, f"{path}/{index}" if known else path, depth + 1, known
                )
                for index, child in enumerate(value)
            ]
        if isinstance(value, str):
            _check_text(value)
        return value


def decode_response(raw: bytes) -> tuple[JsonValue, tuple[str, ...]]:
    """Keep valid response fields when unrelated numbers exceed numeric limits.

    Unsupported numbers become None and produce issue paths. Integer tokens
    above 16 digits never undergo conversion. Bytes and nesting remain
    bounded; duplicate keys, invalid UTF-8, and invalid JSON fail decoding.
    Runtime admission and evidence readers use their own strict decoder.
    """
    if len(raw) > MAX_PROVIDER_BODY_BYTES:
        raise InvalidJSON("Response exceeds the provider body limit")
    try:
        text = raw.decode("utf-8")
    except UnicodeError as error:
        raise InvalidJSON("Response must use UTF-8") from error
    try:
        value = cast(
            _Decoded,
            json.loads(
                text,
                object_pairs_hook=_pairs,
                parse_int=_integer,
                parse_float=_float,
                parse_constant=_constant,
            ),
        )
    except (json.JSONDecodeError, RecursionError) as error:
        raise InvalidJSON("Response is not bounded JSON") from error
    numbers = _Numbers()
    return numbers.clean(value), tuple(numbers.paths)
