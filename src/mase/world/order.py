"""Compute the recorded order in which participants' actions apply each round."""

import hashlib
from collections.abc import Iterable
from typing import Literal

from mase.schema_types import ParticipantId


def action_order(
    participants: Iterable[ParticipantId],
    *,
    mode: Literal["shuffled", "declared"],
    seed: int,
    round: int,
) -> tuple[ParticipantId, ...]:
    """Return the participant order for one round.

    `declared` keeps the given order. `shuffled` sorts by
    SHA-256 of "<seed>:<round>:<participant ID>", so the order is fixed by the
    seed and does not depend on when decisions complete. Each participant's own
    actions keep their proposal order.
    """
    listed = tuple(participants)
    if mode == "declared":
        return listed
    return tuple(
        sorted(
            listed,
            key=lambda participant: hashlib.sha256(
                f"{seed}:{round}:{participant}".encode()
            ).digest(),
        )
    )
