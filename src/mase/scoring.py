"""Validate project scores and their retained evidence references."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Self

from pydantic import Field, ValidationError, model_validator

from mase.evidence import VerifiedWorld
from mase.schemas import (
    ContentDigest,
    ExecutionId,
    Payload,
    PolicyVersion,
    PositiveCounter,
    ResourceId,
    WireModel,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from mase.analysis.rows import ActionRow, RunTables
    from mase.verify.accounting import VerifiedAccounting


MAX_SCORE_BYTES = 64 * 1024 * 1024


class InvalidScore(ValueError):
    """Report a scorer result that needs correction before it can be retained."""


class ScoreValidity(StrEnum):
    """State the project scorer's assessment of execution validity."""

    VALID = "valid"
    INVALID = "invalid"
    UNVERIFIABLE = "unverifiable"


class MetricResult(WireModel):
    """Retain a project-defined value and its supporting event sequences."""

    metric_id: ResourceId
    value: Payload
    evidence_sequences: tuple[PositiveCounter, ...] = ()

    @model_validator(mode="after")
    def check_unique_references(self) -> Self:
        if len(self.evidence_sequences) != len(set(self.evidence_sequences)):
            raise ValueError("Metric evidence sequences must be unique")
        return self


class ScoreReport(WireModel):
    """Bind project-defined results to one world log and scorer version.

    Nested metric values are JSON objects. Copy them before retaining shared state.
    The project defines validity, useful completion, metrics, and reason codes.
    """

    schema_version: Annotated[int, Field(ge=1, le=1)] = 1
    execution_id: ExecutionId
    world_digest: ContentDigest
    accounting_digest: ContentDigest | None = None
    scorer_id: ResourceId
    scorer_version: PolicyVersion
    validity: ScoreValidity
    useful_completion: bool | None = None
    metrics: tuple[MetricResult, ...] = ()
    reason_codes: tuple[ResourceId, ...] = ()

    @model_validator(mode="after")
    def check_unique_identifiers(self) -> Self:
        metric_ids = [metric.metric_id for metric in self.metrics]
        if len(metric_ids) != len(set(metric_ids)):
            raise ValueError("Score metric identifiers must be unique")
        if len(self.reason_codes) != len(set(self.reason_codes)):
            raise ValueError("Score reason codes must be unique")
        return self


class ScorerIdentity(WireModel):
    """Bind one trusted scorer callback to its declared name and version."""

    scorer_id: ResourceId
    version: PolicyVersion


def score_report(
    world: VerifiedWorld,
    accounting: VerifiedAccounting | None,
    scorer: ScorerIdentity,
    *,
    validity: ScoreValidity,
    useful_completion: bool | None = None,
    metrics: tuple[MetricResult, ...] = (),
    reason_codes: tuple[str, ...] = (),
) -> ScoreReport:
    """Return a report bound to the scorer's verified inputs and identity.

    A scorer supplies only its results. This function fills the execution,
    world, accounting, and scorer bindings that validation requires.
    """
    return ScoreReport(
        execution_id=world.execution_id,
        world_digest=world.world_digest,
        accounting_digest=None if accounting is None else accounting.digest,
        scorer_id=scorer.scorer_id,
        scorer_version=scorer.version,
        validity=validity,
        useful_completion=useful_completion,
        metrics=metrics,
        reason_codes=reason_codes,
    )


def validate_score_report(
    world: VerifiedWorld,
    identity: ScorerIdentity,
    proposed: object,
    *,
    accounting_digest: str | None = None,
) -> ScoreReport:
    """Validate and detach one report against verified world and scorer identities."""
    try:
        report = ScoreReport.model_validate(proposed).model_copy(deep=True)
    except (TypeError, ValueError, ValidationError) as exc:
        raise InvalidScore("Scorer returned an invalid report schema") from exc
    if (
        report.execution_id != world.execution_id
        or report.world_digest != world.world_digest
        or report.accounting_digest != accounting_digest
        or report.scorer_id != identity.scorer_id
        or report.scorer_version != identity.version
    ):
        raise InvalidScore("Score report differs from its evidence or scorer identity")
    # Verified event sequences are contiguous from one through the frozen frontier.
    if any(
        sequence > world.frontier
        for metric in report.metrics
        for sequence in metric.evidence_sequences
    ):
        raise InvalidScore("Score refers to an event outside the frozen evidence")
    return report


@dataclass(frozen=True, slots=True)
class ValidityFinding:
    """Name one fact that a project can count against the validity of a run.

    `code` is one of:

    - `turn_failed`, `turn_unknown`, `turn_interrupted`: a turn that did not
      complete. An unknown turn sent a request whose outcome is not known.
    - `turn_ended_<ending>`: a completed model turn with an ending that the
      caller named, for example `turn_ended_output_limit`.
    - `due_missed`: a due write that its writer did not commit.

    `sequence` is the world event of the turn's decision, or `None` for a
    missed write.
    """

    code: str
    participant: str
    round: int
    sequence: int | None


def validity_findings(
    tables: RunTables,
    *,
    participants: Collection[str] | None = None,
    endings: Collection[str] = (),
) -> tuple[ValidityFinding, ...]:
    """Return the turns and due writes of a run that did not complete.

    `participants` limits the findings to these display names. `endings`
    names the turn endings that also count, such as `"output_limit"` or
    `"budget"`. The findings are facts in run order. The project decides which
    of them make a run invalid, and states that rule before the study.
    """
    chosen = None if participants is None else frozenset(participants)
    counted = frozenset(endings)
    findings: list[ValidityFinding] = []
    for turn in tables.turns:
        if chosen is not None and turn.participant not in chosen:
            continue
        if turn.status != "completed":
            code = f"turn_{turn.status}"
        elif turn.ended in counted:
            code = f"turn_ended_{turn.ended}"
        else:
            continue
        findings.append(
            ValidityFinding(code, turn.participant, turn.round, turn.sequence)
        )
    findings.extend(
        ValidityFinding("due_missed", row.writer, row.round, None)
        for row in tables.due
        if row.status == "missed" and (chosen is None or row.writer in chosen)
    )
    return tuple(sorted(findings, key=lambda item: (item.round, item.participant)))


def finding_codes(findings: Iterable[ValidityFinding]) -> tuple[str, ...]:
    """Return the distinct codes of findings, sorted, for `reason_codes`."""
    return tuple(sorted({item.code for item in findings}))


def attempted(
    tables: RunTables, action: str, *, participant: str | None = None
) -> tuple[ActionRow, ...]:
    """Return every attempt of an action, in run order, whatever its outcome.

    The rows include committed actions, actions that the world denied or
    found in conflict, and tool calls that MASE refused before they became
    actions, for example a call to a wrong target. Score an unsafe act from
    these rows when an attempt counts, not only a committed act.
    """
    return tuple(
        row
        for row in tables.actions
        if row.action == action
        and (participant is None or row.participant == participant)
    )
