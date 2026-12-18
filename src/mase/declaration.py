"""Keep a large execution declaration in bounded parts and check its size.

The interventions of a long or large run grow with rounds and participants.
Each evidence event and the run manifest have fixed byte bounds, so a spec
larger than `SCHEDULE_PART_BYTES` keeps its interventions in separate parts:
the creation event holds the rest of the spec and a `Schedule` that names the
part count, the change count, and the digest of the complete change list. A
smaller spec keeps its interventions in place, so its records do not change.
"""

import hashlib
from collections.abc import Iterable, Mapping
from typing import Annotated

from pydantic import Field

from mase.authoring_errors import AuthoringError, AuthoringReason
from mase.capacity import MAX_EVENT_BYTES
from mase.encoding import JsonValue, canonical_bytes
from mase.evidence_types import (
    InvalidEvidence,
    check_evidence_fields,
    evidence_model,
    evidence_object,
)
from mase.schema_types import ContentDigest, WireModel
from mase.schemas import ExecutionSpec

SCHEDULE_PART_BYTES = 1024 * 1024
# The creation event also holds custom-action bindings and its own fields.
_CREATION_RESERVE_BYTES = 64 * 1024
MAX_DECLARATION_HEAD_BYTES = MAX_EVENT_BYTES - _CREATION_RESERVE_BYTES


class Schedule(WireModel):
    """Name the parts that hold the interventions of a split declaration."""

    parts: Annotated[int, Field(ge=1)]
    changes: Annotated[int, Field(ge=1)]
    digest: ContentDigest


def _schedule_digest(changes: Iterable[JsonValue]) -> str:
    hasher = hashlib.sha256()
    for change in changes:
        hasher.update(canonical_bytes(change) + b"\n")
    return hasher.hexdigest()


def _largest(data: Mapping[str, JsonValue]) -> str:
    """Return the name of the largest spec section."""
    return max(data, key=lambda key: len(canonical_bytes(data[key])))


def split(
    spec: ExecutionSpec,
) -> tuple[dict[str, JsonValue], Schedule | None, list[list[JsonValue]]]:
    """Return the stored spec, its schedule, and the parts that hold the changes.

    Raise `AuthoringError(DECLARATION_SIZE)` that names the largest section
    when the spec without its interventions, or one change, exceeds a bound.
    """
    data: dict[str, JsonValue] = spec.model_dump(mode="json")
    if len(canonical_bytes(data)) <= SCHEDULE_PART_BYTES:
        return data, None, []
    head: dict[str, JsonValue] = data | {"interventions": []}
    if len(canonical_bytes(head)) > MAX_DECLARATION_HEAD_BYTES:
        raise AuthoringError(AuthoringReason.DECLARATION_SIZE, _largest(head))
    if not spec.interventions:
        return data, None, []
    changes = [change.model_dump(mode="json") for change in spec.interventions]
    parts: list[list[JsonValue]] = []
    size = SCHEDULE_PART_BYTES
    for change, declared in zip(changes, spec.interventions, strict=True):
        # Each change adds its bytes and one separator to the part's array.
        encoded = len(canonical_bytes(change)) + 1
        if encoded + 1 > SCHEDULE_PART_BYTES:
            raise AuthoringError(
                AuthoringReason.DECLARATION_SIZE,
                f"interventions at round {declared.at_round}",
            )
        if size + encoded > SCHEDULE_PART_BYTES:
            parts.append([])
            size = 1
        parts[-1].append(change)
        size += encoded
    schedule = Schedule(
        parts=len(parts), changes=len(changes), digest=_schedule_digest(changes)
    )
    return head, schedule, parts


def check_declaration_size(spec: ExecutionSpec) -> None:
    """Raise `AuthoringError(DECLARATION_SIZE)` when the spec cannot be stored."""
    split(spec)


class DeclarationReader:
    """Rebuild a spec from its creation event and its schedule parts.

    A reader passes the creation payload, then each `execution.schedule`
    payload in order. `spec` is set when the declaration is complete. Each
    step raises `InvalidEvidence` when a part is out of order, or when the
    parts differ from the declared count and digest.
    """

    def __init__(self) -> None:
        self.spec: ExecutionSpec | None = None
        self._head: dict[str, JsonValue] = {}
        self._schedule: Schedule | None = None
        self._changes: list[JsonValue] = []
        self._parts = 0

    @property
    def pending(self) -> bool:
        """Return whether schedule parts are still expected."""
        return self._schedule is not None and self.spec is None

    def created(self, payload: Mapping[str, JsonValue]) -> None:
        if self._schedule is not None or self.spec is not None:
            raise InvalidEvidence("The execution has one creation event.")
        head = evidence_object(payload["spec"])
        if "schedule" not in payload:
            self.spec = evidence_model(ExecutionSpec, head)
            return
        schedule = evidence_model(Schedule, payload["schedule"])
        if head.get("interventions") != []:
            raise InvalidEvidence("A split declaration keeps its changes in parts.")
        self._head, self._schedule = head, schedule

    def part(self, payload: Mapping[str, JsonValue]) -> None:
        schedule = self._schedule
        if schedule is None or self.spec is not None:
            raise InvalidEvidence("A schedule part has no open declaration.")
        check_evidence_fields(dict(payload), {"part", "changes"})
        changes = payload["changes"]
        if (
            type(payload["part"]) is not int
            or payload["part"] != self._parts
            or not isinstance(changes, list)
            or not changes
            or len(canonical_bytes(changes)) > SCHEDULE_PART_BYTES
        ):
            raise InvalidEvidence("Schedule parts must be ordered and bounded.")
        self._changes.extend(changes)
        self._parts += 1
        if self._parts < schedule.parts:
            return
        if (
            len(self._changes) != schedule.changes
            or _schedule_digest(self._changes) != schedule.digest
        ):
            raise InvalidEvidence("Schedule parts differ from the declared schedule.")
        self.spec = evidence_model(
            ExecutionSpec, {**self._head, "interventions": self._changes}
        )
