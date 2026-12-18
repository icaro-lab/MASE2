"""Shared value checks for detached world evidence replay."""

import json
from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import ValidationError

from mase.encoding import JsonValue, canonical_bytes
from mase.schemas import WireModel

WORLD_FORMAT = "mase.world"
WORLD_FORMAT_VERSION = 2
ACCOUNTING_FORMAT = "mase.accounting"
ACCOUNTING_FORMAT_VERSION = 2


class InvalidEvidence(ValueError):
    """Report evidence that cannot support the declared execution state."""


@dataclass(frozen=True, slots=True)
class VerificationResult:
    """Report the execution and collection counts checked in an export."""

    execution_id: str
    frontier: int
    resources: int
    messages: int
    views: int
    actions: int
    decisions_started: int = 0
    decisions_completed: int = 0
    decisions_failed: int = 0
    decisions_unknown: int = 0
    decisions_interrupted: int = 0
    accounting_required: bool = False
    accounting_sequence: int = 0
    accounting_hash: str | None = None
    rounds_completed: int = 0


def evidence_object(value: JsonValue) -> dict[str, JsonValue]:
    """Require one JSON object in an evidence field."""
    if not isinstance(value, dict):
        raise InvalidEvidence("Evidence field must be an object.")
    return value


def evidence_array(value: JsonValue) -> list[JsonValue]:
    """Require one JSON array in an evidence field."""
    if not isinstance(value, list):
        raise InvalidEvidence("Evidence field must be an array.")
    return value


def evidence_integer(value: JsonValue) -> int:
    """Require a nonnegative JSON integer without accepting booleans."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise InvalidEvidence("Evidence counter must be a nonnegative integer.")
    return value


def evidence_text(value: JsonValue) -> str:
    """Require text in an evidence identifier field."""
    if not isinstance(value, str):
        raise InvalidEvidence("Evidence identifier must be a string.")
    return value


def evidence_model[Model: WireModel](model: type[Model], value: JsonValue) -> Model:
    """Validate one retained JSON value against its closed wire schema."""
    try:
        return model.model_validate_json(
            json.dumps(value, ensure_ascii=False, allow_nan=False)
        )
    except ValidationError as exc:
        raise InvalidEvidence("Evidence contains an invalid versioned schema.") from exc


def check_evidence_fields(value: dict[str, JsonValue], expected: set[str]) -> None:
    """Reject missing or unknown fields in a retained evidence object."""
    if set(value) != expected:
        raise InvalidEvidence("Evidence object has missing or unknown fields.")


def same_evidence(first: JsonValue, second: JsonValue, message: str) -> None:
    """Compare evidence values by their canonical JSON representation."""
    if canonical_bytes(first) != canonical_bytes(second):
        raise InvalidEvidence(message)


def event_line(row: Mapping[str, object]) -> bytes:
    """Encode one stored hash-linked event as one canonical JSON line.

    Stored payloads are canonical, and RFC 8785 orders these keys as written.
    """
    sequence = row["sequence"]
    payload = row["payload"]
    if type(sequence) is not int or not isinstance(payload, bytes):
        raise InvalidEvidence("Stored event has an invalid sequence or payload.")
    return b"".join(
        (
            b'{"event_hash":',
            canonical_bytes(str(row["event_hash"])),
            b',"kind":',
            canonical_bytes(str(row["kind"])),
            b',"payload":',
            payload,
            b',"previous_hash":',
            canonical_bytes(str(row["previous_hash"])),
            b',"sequence":',
            str(sequence).encode("ascii"),
            b"}\n",
        )
    )


WORLD_EVENT_KINDS = frozenset(
    {
        "execution.created",
        "execution.schedule",
        "execution.configured",
        "execution.bound",
        "world.initialized",
        "round.started",
        "observation.delivered",
        "action",
        "decision.started",
        "decision.planned",
        "decision.completed",
        "decision.failed",
        "decision.unknown",
        "decision.interrupted",
        "context.acknowledged",
        "execution.status",
        "execution.stopped",
        "execution.frozen",
        "execution.resumed",
        "provider.frontier",
        "policy.checkpoint",
        "execution.checkpoint",
    }
)
