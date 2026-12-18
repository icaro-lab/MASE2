"""Define read-only inputs and results for trusted completion policies."""

from dataclasses import dataclass
from typing import Protocol

from mase.lifecycle import validate_stop_reason
from mase.view.model import WorldState


@dataclass(frozen=True, slots=True)
class CompletionReason:
    """Name a normal domain outcome that ends the execution.

    Set `value` to a short reason that satisfies the execution stop-reason rules.
    """

    value: str

    def __post_init__(self) -> None:
        validate_stop_reason(self.value)


class CompletionPolicy(Protocol):
    """Evaluate a stable world snapshot and return a terminal reason when ready."""

    @property
    def policy_digest(self) -> str:
        """Return the digest bound to the execution specification."""
        ...

    def evaluate(self, state: WorldState) -> CompletionReason | None:
        """Return a reason when the trusted domain rule ends the execution."""
        ...
