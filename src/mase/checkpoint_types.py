"""Define bounded policy state and durable runner checkpoints."""

from collections.abc import Iterable
from typing import TYPE_CHECKING, Annotated, Literal, Protocol, Self, runtime_checkable

from pydantic import BeforeValidator, Field, JsonValue, model_validator

from mase.encoding import canonical_bytes, digest

if TYPE_CHECKING:
    from mase.world.state import ParticipantState
from mase.schema_types import (
    ContentDigest,
    Counter,
    DispatchId,
    ExecutionId,
    PositiveCounter,
    WireModel,
    integer_version,
)

# Comparison tolerance never increases the retained execution allowance.
CHECKPOINT_TIME_TOLERANCE_SECONDS = 1e-9


class PolicyCheckpoint(WireModel):
    version: Annotated[str, Field(min_length=1, max_length=128)]
    state: JsonValue

    @model_validator(mode="after")
    def bound_state(self) -> Self:
        if len(canonical_bytes(self.model_dump(mode="json"))) > 65_536:
            raise ValueError("Policy checkpoint exceeds 64 KiB")
        return self


@runtime_checkable
class Checkpointable(Protocol):
    def checkpoint_state(self) -> PolicyCheckpoint:
        """Return all private state needed before the next callback."""
        ...

    def restore_checkpoint(self, checkpoint: PolicyCheckpoint) -> None:
        """Restore state without external effects or provider calls."""
        ...


class RunnerCheckpoint(WireModel):
    """Retain where a resumable run stands after a round, or when it pauses.

    Policy states are not repeated here: each `policy.checkpoint` event keeps
    a participant's state when it changes.
    """

    schema_version: Annotated[Literal[2], BeforeValidator(integer_version)] = 2
    execution_id: ExecutionId
    manifest_digest: ContentDigest
    epoch: PositiveCounter
    round: Counter
    end_round: Counter
    cursor: Literal["round", "advance", "finish"]
    completion_reason: Annotated[str, Field(min_length=1, max_length=256)] | None = None
    remaining_seconds: Annotated[float, Field(ge=0, allow_inf_nan=False)]
    active_since: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None = None
    reason: Literal["running", "paused", "suspended", "blocked"]
    world_sequence: Counter
    world_hash: ContentDigest
    accounting_sequence: Counter
    accounting_hash: ContentDigest
    blocked_dispatches: tuple[DispatchId, ...] = ()
    unresolved_accounting: tuple[DispatchId, ...] = ()
    controls_digest: ContentDigest
    completion_state: PolicyCheckpoint | None = None

    @model_validator(mode="after")
    def bound_checkpoint(self) -> Self:
        if self.end_round <= self.round:
            raise ValueError("Checkpoint horizon must follow its current round")
        if self.cursor == "advance" and self.end_round <= self.round + 1:
            raise ValueError("Checkpoint advance requires another round")
        if len(canonical_bytes(self.model_dump(mode="json"))) > 1_048_576:
            raise ValueError("Runner checkpoint exceeds 1 MiB")
        return self


class ResumeUnavailable(ValueError):
    """Reject recovery when its identity, state, or remaining limits are invalid."""


class UncertainDispatch(ResumeUnavailable):
    """Require evidence for an admitted generation before continuing its decision."""


def callback_state(
    callback: object, *, required: bool = False
) -> PolicyCheckpoint | None:
    """Validate a callback's declared state before retaining it."""
    if isinstance(callback, Checkpointable):
        state = callback.checkpoint_state()
        return PolicyCheckpoint.model_validate(state).model_copy(deep=True)
    if required:
        raise ResumeUnavailable(
            "A resumable callback must declare its checkpoint state"
        )
    return None


def participant_state_digest(participants: Iterable["ParticipantState"]) -> str:
    """Bind participant controls in declaration order to a checkpoint."""
    return digest(
        [
            {
                "participant_id": str(item.participant_id),
                "active": item.active,
                "shown": None if item.shown is None else list(item.shown),
                "first_visible_round": item.first_visible_round,
                "pending_reset": item.pending_reset,
                "activation_id": None
                if item.activation_id is None
                else str(item.activation_id),
            }
            for item in participants
        ]
    )
