"""Replay recorded actions only when their declared observation matches."""

import hashlib
from dataclasses import dataclass
from typing import Literal, Self

from pydantic import model_validator

from mase.encoding import canonical_bytes, digest
from mase.schemas import (
    Action,
    ContentDigest,
    Counter,
    WireModel,
)
from mase.view.model import View


class ReplayDivergence(ValueError):
    """Require a compatible recording or an explicit author change before retrying."""


class ReplayStep(WireModel):
    round: Counter
    view_digest: ContentDigest
    actions: tuple[Action, ...]


class _Recording(WireModel):
    schema_version: Literal[1] = 1
    steps: tuple[ReplayStep, ...]

    @model_validator(mode="after")
    def check_round_order(self) -> Self:
        rounds = tuple(step.round for step in self.steps)
        if rounds != tuple(sorted(set(rounds))):
            raise ValueError("Replay rounds must be unique and increasing")
        return self


def view_digest(observation: View) -> str:
    """Hash content and logical round while retaining identifiers inside content."""
    return digest(
        {"content": observation.delivered.content, "round": observation.round}
    )


@dataclass(frozen=True, slots=True, init=False)
class RecordedPolicy:
    """Retain canonical steps and reject incompatible input without remapping IDs."""

    _recording: bytes
    _by_round: dict[int, ReplayStep]

    def __init__(self, steps: tuple[ReplayStep, ...]) -> None:
        recording = _Recording(steps=steps)
        encoded = canonical_bytes(recording.model_dump(mode="json"))
        # A copy decoded from the retained bytes, so mutable JSON in a
        # caller's DTO cannot change the policy.
        decoded = _Recording.model_validate_json(encoded).steps
        object.__setattr__(self, "_recording", encoded)
        object.__setattr__(self, "_by_round", {step.round: step for step in decoded})

    @property
    def steps(self) -> tuple[ReplayStep, ...]:
        return _Recording.model_validate_json(self._recording).steps

    @property
    def policy_digest(self) -> str:
        """Hash canonical schema-version-1 steps, including expected inputs."""
        return hashlib.sha256(self._recording).hexdigest()

    def decide(self, view: View) -> tuple[Action, ...]:
        step = self._by_round.get(view.round)
        if step is None:
            raise ReplayDivergence("Recording has no step for this logical round")
        if step.view_digest != view_digest(view):
            raise ReplayDivergence("View differs from the recorded input")
        for action in step.actions:
            if (
                action.execution_id != view.delivered.execution_id
                or action.participant_id != view.participant_id
            ):
                raise ReplayDivergence(
                    "Recorded action identity differs from its actor"
                )
        return step.actions

    def reset_context(self) -> None:
        """Retain immutable recorded steps; each decision uses only its supplied input."""
        return None
