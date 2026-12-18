"""Describe run failures without retaining exception text or local variables."""

import re
from collections import deque
from typing import Annotated, Literal, Self, cast
from uuid import UUID

from pydantic import BeforeValidator, Field, model_validator

from mase.authoring_errors import AuthoringError
from mase.execution_errors import ExecutionFailure
from mase.input_errors import InputError, InputFileMissing, OutputDirectoryExists
from mase.schema_types import (
    ActionId,
    ContentDigest,
    DispatchId,
    ExecutionId,
    ParticipantId,
    WireModel,
    integer_version,
)

type FailureStage = Literal[
    "initialize",
    "setup",
    "execution",
    "stop",
    "freeze",
    "accounting",
    "world_export",
    "accounting_export",
    "world_verify",
    "accounting_verify",
    "score",
    "analysis",
    "sources",
    "checksums",
    "close",
    "diagnostic",
    "status",
]
type ExecutionOutcome = Literal[
    "not_started",
    "completed",
    "failed",
    "interrupted",
    "paused",
    "suspended",
    "blocked",
]
type EvidenceOutcome = Literal["missing", "retained", "verified", "invalid"]
type AccountingOutcome = Literal[
    "not_required", "missing", "retained", "verified", "invalid"
]
type AnalysisOutcome = Literal["unavailable", "completed", "failed"]
type Symbol = Annotated[str, Field(min_length=1, max_length=128)]

MAX_FAILURES = 32
MAX_EXCEPTION_NODES = 16
MAX_TRACE_FRAMES = 12
MAX_TRACE_VISITS = 256
MAX_STATUS_BYTES = 65_536


class TraceLocation(WireModel):
    module: Symbol
    function: Symbol
    line: int = Field(ge=0)


class ExceptionNode(WireModel):
    error_type: Symbol
    parent: int | None = Field(default=None, ge=0, lt=MAX_EXCEPTION_NODES)
    relation: Literal["root", "cause", "context", "group"]
    frames: tuple[TraceLocation, ...] = Field(max_length=MAX_TRACE_FRAMES)
    execution_id: ExecutionId | None = None
    participant_id: ParticipantId | None = None
    action_id: ActionId | None = None
    provider_dispatch_id: DispatchId | None = None
    # Only declaration and input errors fill these. Their texts are fixed,
    # and a subject is a name that the run inputs already record.
    reason: Symbol | None = None
    subject: Annotated[str, Field(max_length=256)] | None = None


class FailureDiagnostic(WireModel):
    """Describe one failure. Schema 1 has no `reason` or `subject` fields."""

    schema_version: Annotated[Literal[1, 2], BeforeValidator(integer_version)] = 2
    stage: FailureStage
    execution_id: ExecutionId | None = None
    exceptions: tuple[ExceptionNode, ...] = Field(
        min_length=1, max_length=MAX_EXCEPTION_NODES
    )
    truncated: bool


class FailureReference(WireModel):
    stage: FailureStage
    error_type: Symbol
    diagnostic_digest: ContentDigest | None = None


class PacingSummary(WireModel):
    """Report how provider rate limits shaped a run's model requests."""

    throttled_responses: int = Field(default=0, ge=0)
    longest_pause_seconds: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    # The lowest concurrency that pacing admitted; None if it never lowered it.
    min_concurrency: int | None = Field(default=None, ge=1)


# Stages that the timings name: the round loop, then the end of the run.
TIMED_STAGES = (
    "delivery",
    "decisions",
    "commit",
    "verification",
    "tables",
    "transcripts",
    "score",
)


class StageTimings(WireModel):
    """Report the seconds that a run spent in each stage.

    `delivery` builds and records views, `decisions` runs policies and model
    requests, and `commit` applies actions. The other stages follow the run.
    """

    delivery: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    decisions: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    commit: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    verification: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    tables: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    transcripts: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    score: float = Field(default=0.0, ge=0, allow_inf_nan=False)


class RunStatus(WireModel):
    """Report execution, evidence, and analysis outcomes for one run.

    Schema 1 has no `unresolved_cost_nanodollars`; it reads as zero.
    """

    schema_version: Annotated[Literal[1, 2], BeforeValidator(integer_version)] = 2
    failed: bool
    error_type: str | None = Field(max_length=256)
    elapsed_seconds: float = Field(ge=0, allow_inf_nan=False)
    execution: ExecutionOutcome
    world_evidence: EvidenceOutcome
    accounting_evidence: AccountingOutcome
    analysis: AnalysisOutcome
    stop_reason: str | None = None
    started_at: str
    ended_at: str | None = None
    rounds_completed: int = Field(default=0, ge=0)
    decisions: dict[str, int] = Field(default_factory=dict)
    cost_nanodollars: int = Field(default=0, ge=0)
    unresolved_accounting: int = Field(default=0, ge=0)
    unresolved_cost_nanodollars: int = Field(default=0, ge=0)
    remaining_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    failures: tuple[FailureReference, ...] = Field(default=(), max_length=MAX_FAILURES)
    # Present for runs with model participants.
    pacing: PacingSummary | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    timings: StageTimings | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def check_outcomes(self) -> Self:
        if self.failed != (self.error_type is not None):
            raise ValueError("Run failure flag differs from its error type")
        first = self.failures[0].error_type if self.failures else None
        if self.error_type != first:
            raise ValueError("Run error type differs from its first failure")
        if self.execution in {"failed", "interrupted"} and not self.failed:
            raise ValueError("Failed execution requires a failure record")
        if self.analysis == "failed" and not self.failed:
            raise ValueError("Failed analysis requires a failure record")
        if self.analysis == "completed" and (
            self.world_evidence != "verified"
            or self.accounting_evidence not in {"not_required", "verified"}
        ):
            raise ValueError("Completed analysis requires verified source evidence")
        if "invalid" in {self.world_evidence, self.accounting_evidence} and not (
            self.failed
        ):
            raise ValueError("Invalid evidence requires a failure record")
        return self


def _reason(error: BaseException) -> str | None:
    if isinstance(
        error, AuthoringError | InputError | InputFileMissing | OutputDirectoryExists
    ):
        return error.reason.value
    return None


def _symbol(value: str) -> str:
    return (
        value if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.<>]{0,127}", value) else "unknown"
    )


def capture_failure(
    error: BaseException,
    stage: FailureStage,
    *,
    execution_id: ExecutionId | None = None,
) -> FailureDiagnostic:
    """Capture bounded symbolic locations and cause/group relationships.

    Exclude messages, arguments, notes, source lines, paths, and frame locals.
    These fields can contain credentials or participant content. Keep the
    reason code of an authoring or input error and the declared subject of an
    authoring error.
    """
    pending: list[
        tuple[BaseException, int | None, Literal["root", "cause", "context", "group"]]
    ] = [(error, None, "root")]
    nodes: list[ExceptionNode] = []
    seen: set[int] = set()
    truncated = False
    while pending and len(nodes) < MAX_EXCEPTION_NODES:
        current, parent, relation = pending.pop(0)
        if id(current) in seen:
            truncated = True
            continue
        seen.add(id(current))
        frames: deque[TraceLocation] = deque(maxlen=MAX_TRACE_FRAMES)
        trace = current.__traceback__
        visited = 0
        while trace is not None and visited < MAX_TRACE_VISITS:
            module: object = trace.tb_frame.f_globals.get("__name__", "unknown")
            frames.append(
                TraceLocation(
                    module=_symbol(module) if isinstance(module, str) else "unknown",
                    function=_symbol(trace.tb_frame.f_code.co_name),
                    line=trace.tb_lineno,
                )
            )
            trace = trace.tb_next
            visited += 1
        if visited > MAX_TRACE_FRAMES or trace is not None:
            truncated = True
        index = len(nodes)
        nodes.append(
            ExceptionNode(
                error_type=_symbol(type(current).__name__),
                parent=parent,
                relation=relation,
                frames=tuple(frames),
                execution_id=current.execution_id
                if isinstance(current, ExecutionFailure)
                and isinstance(current.execution_id, UUID)
                else None,
                participant_id=current.participant_id
                if isinstance(current, ExecutionFailure)
                and isinstance(current.participant_id, UUID)
                else None,
                action_id=current.action_id
                if isinstance(current, ExecutionFailure)
                and isinstance(current.action_id, UUID)
                else None,
                provider_dispatch_id=current.provider_dispatch_id
                if isinstance(current, ExecutionFailure)
                and isinstance(current.provider_dispatch_id, UUID)
                else None,
                reason=_reason(current),
                subject=current.subject[:256]
                if isinstance(current, AuthoringError) and current.subject
                else None,
            )
        )
        if current.__cause__ is not None:
            pending.append((current.__cause__, index, "cause"))
        elif current.__context__ is not None and not current.__suppress_context__:
            pending.append((current.__context__, index, "context"))
        if isinstance(current, BaseExceptionGroup):
            group = cast(BaseExceptionGroup[BaseException], current)
            pending.extend(
                (child, index, "group")
                for child in group.exceptions[:MAX_EXCEPTION_NODES]
            )
            truncated = truncated or len(group.exceptions) > MAX_EXCEPTION_NODES
    return FailureDiagnostic(
        stage=stage,
        execution_id=execution_id,
        exceptions=tuple(nodes),
        truncated=truncated or bool(pending),
    )
