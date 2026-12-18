"""Declare pure callbacks that have no mutable state between calls."""

from collections.abc import Callable
from dataclasses import dataclass

from mase.agents.controlled import RenderPlan
from mase.authoring import ParticipantPolicy
from mase.checkpoint_types import PolicyCheckpoint, ResumeUnavailable
from mase.completion import CompletionPolicy, CompletionReason
from mase.schemas import Action
from mase.view.model import View, WorldState


class _Stateless:
    def reset_context(self) -> None:
        return None

    def checkpoint_state(self) -> PolicyCheckpoint:
        return PolicyCheckpoint(version="stateless", state=None)

    def restore_checkpoint(self, checkpoint: PolicyCheckpoint) -> None:
        if checkpoint != self.checkpoint_state():
            raise ResumeUnavailable("Stateless callback has an incompatible checkpoint")


@dataclass(frozen=True, slots=True)
class StatelessPolicy(_Stateless):
    """Declare that a scripted policy depends only on configuration and observation."""

    policy: ParticipantPolicy

    @property
    def policy_digest(self) -> str | None:
        value = getattr(self.policy, "policy_digest", None)
        return value if isinstance(value, str) else None

    def decide(self, view: View) -> tuple[Action, ...]:
        return self.policy.decide(view)


@dataclass(frozen=True, slots=True)
class StatelessController(_Stateless):
    """Declare that a controller depends only on configuration and observation."""

    controller: Callable[[View], RenderPlan]

    def __call__(self, view: View) -> RenderPlan:
        return self.controller(view)


@dataclass(frozen=True, slots=True)
class StatelessCompletion(_Stateless):
    """Declare that completion depends only on configuration and world snapshot."""

    completion: CompletionPolicy

    @property
    def policy_digest(self) -> str:
        return self.completion.policy_digest

    def evaluate(self, state: WorldState) -> CompletionReason | None:
        return self.completion.evaluate(state)
