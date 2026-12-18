"""Interfaces for participant policies and helpers to declare participants."""

from collections.abc import Mapping, Sequence
from typing import Protocol, cast
from uuid import UUID, uuid5

from mase.capacity import MAX_PARTICIPANTS
from mase.schemas import (
    Action,
    ExecutionSpec,
    ParticipantId,
    ParticipantSpec,
)
from mase.view.model import View


def make_participants(
    count: int,
    *,
    namespace: UUID,
    prefix: str = "agent",
    names: Sequence[str] | None = None,
) -> tuple[ParticipantSpec, ...]:
    """Declare `count` scripted participants with stable identities.

    Participant `i` has the default name `{prefix}-{i}`, numbered from 1, and
    the ID `uuid5(namespace, "{prefix}-{i}")`. `names` replaces the shown names
    in order; the IDs stay derived from the default names. Keep one namespace
    per project so that a position keeps its identity across executions.
    """
    if type(count) is not int or not 1 <= count <= MAX_PARTICIPANTS:
        raise ValueError(f"Participant count must be between 1 and {MAX_PARTICIPANTS}")
    if names is not None and len(names) != count:
        raise ValueError("Give one name for each participant")
    return tuple(
        ParticipantSpec(
            participant_id=ParticipantId(uuid5(namespace, f"{prefix}-{index}")),
            name=f"{prefix}-{index}" if names is None else names[index - 1],
        )
        for index in range(1, count + 1)
    )


def rename(
    participants: Sequence[ParticipantSpec], names: Mapping[int | ParticipantId, str]
) -> tuple[ParticipantSpec, ...]:
    """Return participants with new names for selected positions or IDs.

    Positions count from 1. Identities do not change.
    """
    updated: list[ParticipantSpec] = []
    for index, participant in enumerate(participants, start=1):
        name = names.get(index, names.get(participant.participant_id))
        if name is None:
            updated.append(participant)
        else:
            updated.append(
                ParticipantSpec.model_validate_json(
                    participant.model_copy(update={"name": name}).model_dump_json()
                )
            )
    return tuple(updated)


class ParticipantPolicy(Protocol):
    """Return an ordered action batch for one round's view.

    `view.act(...)` creates actions by resource and participant names.
    """

    def decide(self, view: View) -> tuple[Action, ...]:
        """Use the view to propose actions."""
        ...


def validate_action_batch(
    batch: object, spec: ExecutionSpec, participant: ParticipantId, limit: int
) -> tuple[Action, ...]:
    """Copy a bounded action batch and check its execution and actor identity.

    `limit` is the participant's actions per round.
    """
    if not isinstance(batch, tuple):
        raise ValueError("Policy must return a tuple of actions")
    actions = cast(tuple[object, ...], batch)
    if len(actions) > limit:
        raise ValueError("Policy batch exceeds the per-round action limit")
    retained: list[Action] = []
    for action in actions:
        if not isinstance(action, Action):
            raise ValueError("Policy batch contains an invalid action")
        # Nested JSON fields require copies even when model fields are frozen.
        copied = Action.model_validate(action).model_copy(deep=True)
        if copied.execution_id != spec.execution_id or copied.participant_id != (
            participant
        ):
            raise ValueError("Action identity differs from its policy binding")
        retained.append(copied)
    return tuple(retained)
