"""Validate execution status changes and stop reasons."""

import unicodedata
from enum import StrEnum

from mase.schemas import ExecutionStatus

_ALLOWED: dict[ExecutionStatus, frozenset[ExecutionStatus]] = {
    ExecutionStatus.READY: frozenset(
        {ExecutionStatus.RUNNING, ExecutionStatus.DRAINING}
    ),
    ExecutionStatus.RUNNING: frozenset({ExecutionStatus.DRAINING}),
    ExecutionStatus.DRAINING: frozenset({ExecutionStatus.FROZEN}),
    ExecutionStatus.FROZEN: frozenset(),
}


class StopReason(StrEnum):
    """Name why MASE stopped a run.

    A completion policy and an operator can give other stop reasons. Those
    are free text and belong to the project or the operator.
    """

    COMPLETED = "completed"
    HORIZON_EXHAUSTED = "horizon_exhausted"
    PROVIDER_CONFIGURATION = "provider_configuration"
    PROVIDER_OUTAGE = "provider_outage"
    PROVIDER_ACCOUNT = "provider_account"
    BUDGET_EXHAUSTED = "budget_exhausted"
    STORAGE_EXHAUSTED = "storage_exhausted"
    USAGE_OVERRUN = "usage_overrun"
    CREDENTIAL_EXPOSURE = "credential_exposure"
    FAILED_DECISIONS = "failed_decisions"
    WALL_LIMIT = "wall_limit"
    POLICY_FAILURE = "policy_failure"
    COMPLETION_POLICY_FAILURE = "completion_policy_failure"
    INTERRUPTED = "interrupted"
    EXECUTION_FAILURE = "execution_failure"
    APPLICATION_FAILURE = "application_failure"


# The round scheduler returns these stops when the run cannot continue. The
# application then reports the execution as failed.
FAILING_STOPS = frozenset(
    {
        StopReason.PROVIDER_CONFIGURATION,
        StopReason.PROVIDER_OUTAGE,
        StopReason.PROVIDER_ACCOUNT,
        StopReason.BUDGET_EXHAUSTED,
        StopReason.STORAGE_EXHAUSTED,
        StopReason.USAGE_OVERRUN,
        StopReason.CREDENTIAL_EXPOSURE,
        StopReason.FAILED_DECISIONS,
    }
)


# The cause of each stop and the execution status that it gives. The
# reference generates its stop table from these entries.
STOP_CAUSES: dict[StopReason, tuple[str, str]] = {
    StopReason.COMPLETED: (
        "The last round ended in a run without a completion rule.",
        "completed",
    ),
    StopReason.HORIZON_EXHAUSTED: (
        "The last round ended before the completion rule stopped the run.",
        "completed",
    ),
    StopReason.PROVIDER_CONFIGURATION: (
        "The provider answered HTTP 400, 401, 403, or 404, other than for a "
        "used-up key limit.",
        "failed",
    ),
    StopReason.PROVIDER_OUTAGE: (
        "In two consecutive rounds, model turns failed at the provider and no "
        "model turn received a response. Skipped turns do not count.",
        "failed",
    ),
    StopReason.PROVIDER_ACCOUNT: (
        "A local spending limit withheld the request, or the provider reported "
        "insufficient funds or an exhausted key limit. A resumable run suspends "
        "until funding is available.",
        "failed",
    ),
    StopReason.BUDGET_EXHAUSTED: (
        "Every model turn of a round ended because its budget is used up.",
        "failed",
    ),
    StopReason.STORAGE_EXHAUSTED: (
        "An evidence log reached its capacity, or the file system had too "
        "little free space for the next round and the export.",
        "failed",
    ),
    StopReason.USAGE_OVERRUN: (
        "A response reported more tokens or cost than its reservation.",
        "failed",
    ),
    StopReason.CREDENTIAL_EXPOSURE: (
        "A model request contained the transport credential. MASE sent nothing.",
        "failed",
    ),
    StopReason.FAILED_DECISIONS: (
        "Failed turns of kinds provider, response, unknown, and skipped exceed "
        "`limits.max_failed_decisions`.",
        "failed",
    ),
    StopReason.WALL_LIMIT: ("The run reached `limits.wall_limit_seconds`.", "failed"),
    StopReason.POLICY_FAILURE: (
        "Project code or MASE code raised an error in a turn.",
        "failed",
    ),
    StopReason.COMPLETION_POLICY_FAILURE: (
        "The completion rule raised an error.",
        "failed",
    ),
    StopReason.INTERRUPTED: (
        "The process stopped, for example after an interrupt signal.",
        "interrupted, or suspended for a resumable run",
    ),
    StopReason.EXECUTION_FAILURE: (
        "An error outside a turn stopped the rounds of the run, for example in "
        "a custom action.",
        "failed",
    ),
    StopReason.APPLICATION_FAILURE: (
        "An error outside the rounds of the run stopped the run.",
        "failed",
    ),
}
if set(STOP_CAUSES) != set(StopReason) or any(
    STOP_CAUSES[reason][1] != "failed" for reason in FAILING_STOPS
):
    raise RuntimeError("Each stop reason needs one cause and execution status.")


class InvalidTransition(ValueError):
    """Report a status change that the execution rules prohibit."""


def validate_stop_reason(reason: object) -> str:
    """Preserve bounded Unicode text after rejecting control characters."""
    if not isinstance(reason, str):
        raise ValueError("Stop reason must be text.")
    try:
        encoded = reason.encode("utf-8")
    except UnicodeError as exc:
        raise ValueError("Stop reason must contain valid Unicode.") from exc
    if not 1 <= len(encoded) <= 256 or not reason.strip():
        raise ValueError("Stop reason must contain 1 through 256 UTF-8 bytes.")
    if any(unicodedata.category(character) in {"Cc", "Cf"} for character in reason):
        raise ValueError("Stop reason must exclude control characters.")
    return reason


def transition(current: ExecutionStatus, requested: ExecutionStatus) -> ExecutionStatus:
    """Validate a status change without changing stored state."""
    if requested not in _ALLOWED[current]:
        raise InvalidTransition(f"Cannot change status from {current} to {requested}")
    return requested
