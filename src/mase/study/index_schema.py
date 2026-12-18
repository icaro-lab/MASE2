"""Use the same study outcome for Python and runs.csv."""

from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Literal

from mase.run_costs import saved_costs
from mase.schema_types import ExecutionId
from mase.scoring import ScoreValidity
from mase.study.attempts import AttemptClaim, AttemptOutcome

type StudyRunStatus = Literal[
    "pending",
    "completed",
    "failed",
    "interrupted",
    "paused",
    "suspended",
    "blocked",
]


@dataclass(frozen=True, slots=True)
class StudyRunRow:
    """Describe one assigned run from the study index."""

    condition: str
    replicate: str
    attempt: int = field(default=1, kw_only=True)
    execution_id: ExecutionId
    seed: int | None
    status: StudyRunStatus
    accepted: bool = field(default=False, kw_only=True)
    stop_reason: str | None
    rounds_completed: int | None
    decisions_completed: int | None
    decisions_failed: int | None
    decisions_unknown: int | None
    cost_nanodollars: int | None
    unresolved_cost_nanodollars: int | None = field(default=None, kw_only=True)
    useful_completion: bool | None
    validity: ScoreValidity | None
    started_at: str | None
    ended_at: str | None
    path: str
    error_type: str | None
    design_digest: str | None = None
    response_source: str = "unknown"
    simulated_nanodollars: int | None = None
    known_charges_nanodollars: int | None = None
    pending_charges_nanodollars: int | None = None

    def with_outcome(self, directory: Path, outcome: AttemptOutcome) -> "StudyRunRow":
        status = outcome.run_status
        if status is None:
            return self
        costs = saved_costs(directory, status)
        score = outcome.score
        return replace(
            self,
            status=outcome.status,
            stop_reason=status.stop_reason,
            rounds_completed=status.rounds_completed,
            decisions_completed=status.decisions.get("completed", 0),
            decisions_failed=status.decisions.get("failed", 0),
            decisions_unknown=status.decisions.get("unknown", 0),
            cost_nanodollars=status.cost_nanodollars,
            unresolved_cost_nanodollars=status.unresolved_cost_nanodollars,
            useful_completion=None if score is None else score.useful_completion,
            validity=None if score is None else score.validity,
            started_at=status.started_at,
            ended_at=status.ended_at,
            error_type=status.error_type,
            **asdict(costs),
        )

    def csv_row(self) -> dict[str, str]:
        def text(value: object) -> str:
            if value is None:
                return ""
            return str(value).lower() if isinstance(value, bool) else str(value)

        return {key: text(value) for key, value in asdict(self).items()}


def study_row(
    directory: Path,
    claim: AttemptClaim,
    outcome: AttemptOutcome,
    selected: set[tuple[str, str]],
) -> StudyRunRow:
    return StudyRunRow(
        condition=claim.condition,
        replicate=claim.replicate,
        execution_id=claim.execution_id,
        seed=claim.seed,
        status=outcome.status,
        stop_reason=None,
        rounds_completed=None,
        decisions_completed=None,
        decisions_failed=None,
        decisions_unknown=None,
        cost_nanodollars=None,
        useful_completion=None,
        validity=None,
        started_at=None,
        ended_at=None,
        path=claim.path,
        error_type=None,
        attempt=claim.attempt,
        accepted=outcome.select(claim, selected),
        design_digest=claim.design_digest,
    ).with_outcome(directory, outcome)


STUDY_INDEX_COLUMNS = tuple(column.name for column in fields(StudyRunRow))

# Format 1 index: one row for each replicate.
FORMAT_1_INDEX_COLUMNS: tuple[str, ...] = (
    "condition",
    "replicate",
    "execution_id",
    "seed",
    "status",
    "stop_reason",
    "rounds_completed",
    "decisions_completed",
    "decisions_failed",
    "decisions_unknown",
    "cost_nanodollars",
    "useful_completion",
    "validity",
    "started_at",
    "ended_at",
    "path",
    "error_type",
)
