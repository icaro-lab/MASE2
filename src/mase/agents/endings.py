"""Name the cause of each failed model turn and the stops that follow.

A model turn that does not complete records a reason code in its decision.
Each code has exactly one cause kind. The round scheduler applies the stop
rules below to the decision records of a round. Records survive a restart,
so a resumed round counts every turn, including turns of an earlier process.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum

from mase.agents.steps import StepEnd
from mase.lifecycle import StopReason


class FailureKind(StrEnum):
    """Name the cause of a model turn that did not complete."""

    # Transport errors, HTTP errors after the retries, configuration errors.
    PROVIDER = "provider"
    # A response arrived, but it breaks the response schema, or it holds no
    # usable answer for a controlled participant.
    RESPONSE = "response"
    # The participant or shared budget cannot pay for another request.
    BUDGET = "budget"
    # An input limit or the turn time limit ended the turn before a response.
    LIMIT = "limit"
    # The run closed provider admission, after an overrun or a stop.
    CLOSED = "closed"
    # The accounting log has no room for another request.
    STORAGE = "storage"
    # A sent request has no known outcome.
    UNKNOWN = "unknown"
    # The operator resumed with `unknown_on_resume="skip"`.
    SKIPPED = "skipped"


_KINDS: dict[str, FailureKind] = {
    StepEnd.PROVIDER_ERROR: FailureKind.PROVIDER,
    StepEnd.CONFIGURATION: FailureKind.PROVIDER,
    StepEnd.UNKNOWN: FailureKind.UNKNOWN,
    StepEnd.UNKNOWN_AT_RESUME: FailureKind.SKIPPED,
    StepEnd.BUDGET: FailureKind.BUDGET,
    StepEnd.INPUT_LIMIT: FailureKind.LIMIT,
    StepEnd.TIME_LIMIT: FailureKind.LIMIT,
    StepEnd.ADMISSION_CLOSED: FailureKind.CLOSED,
    StepEnd.CREDENTIAL_EXPOSURE: FailureKind.PROVIDER,
    StepEnd.EVIDENCE_CAPACITY: FailureKind.STORAGE,
    "invalid_response": FailureKind.RESPONSE,
    "unusable_answer": FailureKind.RESPONSE,
}
# Every step ending except a response can end a turn without completing it.
_RESPONSE_ENDS = {"invalid_response", "unusable_answer"}
if set(_KINDS) != {end.value for end in StepEnd} - {"response"} | _RESPONSE_ENDS:
    raise RuntimeError("Each turn failure reason needs exactly one failure kind.")

# The meaning of each reason code. The reference generates its turn failure
# table from these entries, with the kind of each code.
REASON_MEANINGS: dict[str, str] = {
    StepEnd.PROVIDER_ERROR: "The request failed after the permitted retries.",
    StepEnd.CONFIGURATION: (
        "HTTP 400, 401, 403, or 404, other than for a used-up key limit. The run stops."
    ),
    "invalid_response": "The response breaks the Responses schema.",
    "unusable_answer": (
        "MASE could read the response, but the writer supplied no usable messages "
        "after `answer_retries`. The text was missing, outside the required "
        "format or refused by the controller. "
        "`dispatches.csv` names the cause of each attempt."
    ),
    StepEnd.BUDGET: "The participant or shared budget cannot pay for the request.",
    StepEnd.INPUT_LIMIT: "The request exceeds an input limit.",
    StepEnd.TIME_LIMIT: "The turn time limit passed before a response.",
    StepEnd.ADMISSION_CLOSED: "The run accepts no new provider request.",
    StepEnd.EVIDENCE_CAPACITY: (
        "The accounting log has too little space left for the request and its reserve. The run stops."
    ),
    StepEnd.CREDENTIAL_EXPOSURE: (
        "The request holds the transport credential. MASE keeps and sends "
        "nothing, and the run stops."
    ),
    StepEnd.UNKNOWN: "A sent request has no known outcome.",
    StepEnd.UNKNOWN_AT_RESUME: (
        'The operator resumed with `unknown_on_resume="skip"`.'
    ),
}
if set(REASON_MEANINGS) != set(_KINDS):
    raise RuntimeError("Each turn failure reason needs exactly one meaning.")

# Declared limits and operator choices are not faults. They do not count
# toward `Limits.max_failed_decisions`.
_COUNTED = frozenset(
    {
        FailureKind.PROVIDER,
        FailureKind.RESPONSE,
        FailureKind.UNKNOWN,
        FailureKind.SKIPPED,
    }
)


def failure_kind(reason: str) -> FailureKind:
    """Return the cause kind of a failed turn's reason code.

    Raise `ValueError` for a code that no model policy of MASE records.
    """
    kind = _KINDS.get(reason)
    if kind is None:
        raise ValueError(f"Unknown turn failure reason: {reason}")
    return kind


@dataclass(frozen=True, slots=True)
class TurnEnd:
    """Hold the status and reason code of one model decision."""

    status: str
    reason: str | None

    @property
    def kind(self) -> FailureKind | None:
        return None if self.reason is None else failure_kind(self.reason)


def counted_failures(reasons: Iterable[str]) -> int:
    """Return how many failed turns count toward the failed-turn limit."""
    return sum(failure_kind(reason) in _COUNTED for reason in reasons)


def _outage(ends: Sequence[TurnEnd]) -> bool:
    """Return whether a round shows the provider as unavailable.

    A turn failed at the provider, and no turn received a response.
    Skipped turns are the operator's choice and give no evidence.
    """
    seen = [end for end in ends if end.kind is not FailureKind.SKIPPED]
    return any(
        end.kind in {FailureKind.PROVIDER, FailureKind.UNKNOWN} for end in seen
    ) and all(
        end.status != "completed" and end.kind is not FailureKind.RESPONSE
        for end in seen
    )


def round_stop(
    current: Sequence[TurnEnd], previous: Sequence[TurnEnd]
) -> StopReason | None:
    """Return the stop that the model turns of a round require, or None.

    `current` and `previous` hold the model decisions of this round and of
    the round before it. One round without a provider is a transient fault
    for a run with few models, so the outage rule needs two rounds.
    """
    # Evidence space does not return during a run, so one turn is enough.
    if any(end.kind is FailureKind.STORAGE for end in current):
        return StopReason.STORAGE_EXHAUSTED
    if current and all(end.kind is FailureKind.BUDGET for end in current):
        return StopReason.BUDGET_EXHAUSTED
    if _outage(current) and _outage(previous):
        return StopReason.PROVIDER_OUTAGE
    return None
