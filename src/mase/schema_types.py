"""Share strict wire values and identities across execution schemas."""

import math
from typing import Annotated, NewType
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, JsonValue

from mase.encoding import DEFAULT_MAX_BYTES, parse_json

MAX_SAFE_INTEGER = 2**53 - 1

ExecutionId = NewType("ExecutionId", UUID)
ParticipantId = NewType("ParticipantId", UUID)
ActionId = NewType("ActionId", UUID)
ViewId = NewType("ViewId", UUID)
DispatchId = NewType("DispatchId", UUID)
AttemptId = NewType("AttemptId", UUID)
ActivationId = NewType("ActivationId", UUID)


def unicode_text(value: str) -> str:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("JSON text must contain valid Unicode") from exc
    return value


def _valid_json(value: JsonValue) -> JsonValue:
    if isinstance(value, str):
        unicode_text(value)
    elif isinstance(value, bool) or value is None:
        pass
    elif isinstance(value, int):
        if abs(value) > MAX_SAFE_INTEGER:
            raise ValueError("JSON integer exceeds the exact number range")
    elif isinstance(value, float):
        if not math.isfinite(value) or abs(value) > MAX_SAFE_INTEGER:
            raise ValueError(
                "JSON numbers must be finite and within the exact number range"
            )
    elif isinstance(value, list):
        for item in value:
            _valid_json(item)
    else:
        for key, item in value.items():
            _valid_json(key)
            _valid_json(item)
    return value


def integer_version(value: object) -> object:
    if type(value) is not int:
        raise ValueError("Version must be an integer")
    return value


type Payload = Annotated[JsonValue, AfterValidator(_valid_json)]
type Counter = Annotated[int, Field(ge=0, le=MAX_SAFE_INTEGER)]
type PositiveCounter = Annotated[int, Field(ge=1, le=MAX_SAFE_INTEGER)]
type ResourceId = Annotated[
    str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-][A-Za-z0-9_.:-]*$")
]
type ContentDigest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type PolicyVersion = Annotated[
    str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
]
type Operation = Annotated[
    str, Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_.]*$")
]


# A setting that an author can give as an enum member or as its string value.
# Wire models are strict, so this field type relaxes only the enum check.
type Choice[E] = Annotated[E, Field(strict=False)]


class WireModel(BaseModel):
    """Freeze fields; owners must copy nested JSON before retaining state."""

    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, revalidate_instances="always"
    )


def decode_wire_model[Model: WireModel](
    model: type[Model], raw: bytes, *, max_bytes: int = DEFAULT_MAX_BYTES
) -> Model:
    """Validate bounded JSON and its schema before any canonical normalization.

    The first parse rejects duplicate keys and unsupported JSON values. Validate
    the original bytes so a floating-point counter cannot become an integer
    through canonical encoding before the schema checks its type.
    """
    parse_json(raw, max_bytes=max_bytes)
    return model.model_validate_json(raw)
