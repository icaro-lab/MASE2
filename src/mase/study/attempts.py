"""Keep the attempts of study cells in an append-only, hash-chained log.

The study records which run belongs to each condition and replicate.
It also records why MASE allowed another attempt. Each run keeps its own outcome. The log has
the event form of the run logs, so a reader checks it the same way.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from mase.checkpoints import state_can_resume
from mase.encoding import JsonValue, canonical_bytes, parse_json
from mase.input_errors import RunCheckFailed
from mase.run_artifacts import read_private
from mase.run_checksums import check_run_summary
from mase.run_layout import RunLayout
from mase.run_manifest import (
    MAX_RUN_MANIFEST_BYTES,
    RunManifest,
    condition_digest,
    design_digest,
    runtime_digest,
)
from mase.run_outcomes import MAX_STATUS_BYTES, RunStatus
from mase.run_scores import read_score
from mase.schema_types import (
    ContentDigest,
    ExecutionId,
    PolicyVersion,
    PositiveCounter,
    ResourceId,
    WireModel,
    decode_wire_model,
)
from mase.scoring import MAX_SCORE_BYTES, ScoreReport, ScorerIdentity, ScoreValidity
from mase.storage import event_hash

ATTEMPTS_FILE = "attempts.jsonl"
CLAIMED = "attempt.claimed"
STARTED = "attempt.started"
SCORED = "study.scored"
MAX_ATTEMPT_LOG_BYTES = 64 * 1024 * 1024
GENESIS = "0" * 64

# Execution outcomes that a later resume can still change.
_RESUMABLE = frozenset({"pending", "interrupted", "paused", "suspended", "blocked"})


class ReplacedAttempt(WireModel):
    """Name the earlier attempt of a cell and the outcome that allowed another."""

    execution_id: ExecutionId
    status: str = Field(max_length=64)
    stop_reason: str | None = Field(default=None, max_length=256)
    validity: str | None = Field(default=None, max_length=64)


class AttemptClaim(WireModel):
    """Assign one execution to one attempt of a study cell."""

    condition: str = Field(min_length=1, max_length=128)
    replicate: str = Field(min_length=1, max_length=128)
    attempt: PositiveCounter
    execution_id: ExecutionId
    seed: Annotated[int, Field(ge=0)]
    design_digest: ContentDigest
    condition_digest: ContentDigest | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The platform and run settings; the same for every attempt of a study.
    runtime_digest: ContentDigest
    path: str = Field(min_length=1, max_length=512)
    claimed_at: str = Field(min_length=1, max_length=64)
    tracks_start: bool = Field(default=False, exclude_if=lambda v: not v)
    replaces: ReplacedAttempt | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


def attempt_path(condition: str, replicate: str, attempt: int) -> str:
    """Return the folder of an attempt, relative to the study folder."""
    return f"runs/{condition}/{replicate}/a{attempt}"


class StudyScored(WireModel):
    """Name the scorer version that decides acceptance from this event on."""

    scorer_id: ResourceId
    version: PolicyVersion
    scored_at: str = Field(min_length=1, max_length=64)


@dataclass(slots=True)
class LogEnd:
    """Track the checked end of the log while one scheduler holds the study lock."""

    size: int = 0
    sequence: int = 0
    digest: str = GENESIS


@dataclass(frozen=True, slots=True)
class StudyLog:
    """Hold the checked attempt claims and the scorer that the study uses.

    `scorer` is None until the study is scored again; each run's own score
    then decides.
    """

    claims: tuple[AttemptClaim, ...]
    scorer: ScorerIdentity | None
    end: LogEnd
    unstarted: frozenset[ExecutionId] = frozenset()
    designs: dict[str, str] = field(default_factory=dict[str, str])


def read_log(directory: Path) -> StudyLog:
    """Read and check the attempt log of a study folder.

    Raise `ValueError` when the chain, an event, or a claim is invalid.
    """
    path = directory / ATTEMPTS_FILE
    if not path.exists() and not path.is_symlink():
        return StudyLog((), None, LogEnd())
    raw = read_private(path, limit=MAX_ATTEMPT_LOG_BYTES)
    claims: list[AttemptClaim] = []
    scorer: ScorerIdentity | None = None
    previous = GENESIS
    executions: set[ExecutionId] = set()
    unstarted: set[ExecutionId] = set()
    cells: dict[tuple[str, str], AttemptClaim] = {}
    designs: dict[str, str] = {}
    runtime: str | None = None
    sequence = 0
    for sequence, line in enumerate(raw.splitlines(), start=1):
        event = parse_json(line, max_bytes=len(line) + 1)
        if not isinstance(event, dict) or set(event) != {
            "event_hash",
            "kind",
            "payload",
            "previous_hash",
            "sequence",
        }:
            raise ValueError("The fields of the study event do not match the schema")
        if canonical_bytes(event) != line:
            raise ValueError("Study attempt event is not canonical JSON")
        kind = event["kind"]
        if (
            kind not in {CLAIMED, SCORED, STARTED}
            or event["sequence"] != sequence
            or event["previous_hash"] != previous
        ):
            raise ValueError("Study attempt log breaks its chain")
        payload = canonical_bytes(event["payload"])
        expected = event_hash(sequence, str(kind), payload, previous)
        if event["event_hash"] != expected:
            raise ValueError("Study attempt event hash is invalid")
        previous = expected
        if kind == STARTED:
            identity = event["payload"]
            if not isinstance(identity, dict) or set(identity) != {"execution_id"}:
                raise ValueError("Invalid study start event")
            try:
                execution = ExecutionId(UUID(str(identity["execution_id"])))
            except ValueError as exc:
                raise ValueError("Invalid study start identity") from exc
            if execution not in unstarted:
                raise ValueError("The study start has no matching unstarted attempt")
            unstarted.remove(execution)
            continue
        if kind == SCORED:
            scored = decode_wire_model(StudyScored, payload, max_bytes=len(line))
            scorer = ScorerIdentity(scorer_id=scored.scorer_id, version=scored.version)
            continue
        claim = decode_wire_model(AttemptClaim, payload, max_bytes=len(line))
        key = (claim.condition, claim.replicate)
        prior = cells.get(key)
        if (
            claim.execution_id in executions
            or claim.attempt != (prior.attempt + 1 if prior else 1)
            or (
                prior is not None
                and (
                    claim.replaces is None
                    or claim.replaces.execution_id != prior.execution_id
                )
            )
            or claim.path
            != attempt_path(claim.condition, claim.replicate, claim.attempt)
            or (claim.attempt > 1) != (claim.replaces is not None)
        ):
            raise ValueError("Study attempt log has an invalid claim")
        if runtime is not None and claim.runtime_digest != runtime:
            raise ValueError("Study attempt log mixes runtimes")
        if (
            claim.condition_digest is not None
            and designs.setdefault(claim.condition, claim.condition_digest)
            != claim.condition_digest
        ):
            raise ValueError(
                f"Different designs recorded for condition {claim.condition}."
            )
        runtime = claim.runtime_digest
        executions.add(claim.execution_id)
        if claim.tracks_start:
            unstarted.add(claim.execution_id)
        cells[key] = claim
        claims.append(claim)
    return StudyLog(
        tuple(claims),
        scorer,
        LogEnd(len(raw), sequence, previous),
        frozenset(unstarted),
        designs,
    )


def check_run_folders(directory: Path, claims: tuple[AttemptClaim, ...]) -> None:
    """Check that the log accounts for every run, without opening working databases."""
    expected = {claim.path for claim in claims}
    root = directory / "runs"
    if root.is_symlink():
        raise RunCheckFailed("The runs folder cannot be a symbolic link.")
    if not root.exists():
        return
    if not root.is_dir():
        raise RunCheckFailed("Expected a directory named runs.")

    def visit(parent: Path, depth: int) -> None:
        for path in parent.iterdir():
            if path.is_symlink():
                raise RunCheckFailed("The study contains a link in its run folders.")
            if not path.is_dir():
                if path.name in {"run.json", "status.json"}:
                    raise RunCheckFailed(
                        "A run is outside the expected attempt folder."
                    )
                continue
            if depth < 3:
                visit(path, depth + 1)
            elif path.relative_to(directory).as_posix() not in expected:
                # A running process prepares a run in a temporary directory.
                if path.name.startswith(".mase-setup-"):
                    continue
                raise RunCheckFailed(
                    "A run folder is absent from attempts.jsonl. Check the original attempt log."
                )

    visit(root, 1)


def append_attempt(directory: Path, claim: AttemptClaim, end: LogEnd) -> None:
    """Append one claim to the attempt log. The caller holds the study lock."""
    _append(directory, CLAIMED, claim.model_dump(mode="json"), end)


def append_start(directory: Path, execution: ExecutionId, end: LogEnd) -> None:
    """Record the start before any participant or provider can act."""
    _append(directory, STARTED, {"execution_id": str(execution)}, end)


def append_scored(directory: Path, scored: StudyScored) -> None:
    """Record the scorer of the study. The caller holds the study lock."""
    _append(directory, SCORED, scored.model_dump(mode="json"), read_log(directory).end)


def _append(
    directory: Path, kind: str, payload: dict[str, JsonValue], end: LogEnd
) -> None:
    path = directory / ATTEMPTS_FILE
    sequence = end.sequence + 1
    previous = end.digest
    digest = event_hash(sequence, kind, canonical_bytes(payload), previous)
    event: dict[str, JsonValue] = {
        "event_hash": digest,
        "kind": kind,
        "payload": payload,
        "previous_hash": previous,
        "sequence": sequence,
    }
    descriptor = os.open(
        path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600
    )
    try:
        if os.fstat(descriptor).st_size != end.size:
            raise RunCheckFailed("The study log changed during scheduling.")
        line = canonical_bytes(event) + b"\n"
        if end.size + len(line) > MAX_ATTEMPT_LOG_BYTES or os.write(
            descriptor, line
        ) != len(line):
            raise RunCheckFailed("Cannot append the study event.")
        os.fsync(descriptor)
        end.size += len(line)
        end.sequence = sequence
        end.digest = digest
    finally:
        os.close(descriptor)


@dataclass(frozen=True, slots=True)
class AttemptOutcome:
    """Hold the retained outcome of one attempt, as its run folder reports it.

    `score` is the report of the scorer that decides, and `scored` tells
    whether a scorer decides at all: the study's scorer, or else the scorer
    that the run declared.
    """

    status: Literal[
        "pending",
        "completed",
        "failed",
        "interrupted",
        "paused",
        "suspended",
        "blocked",
    ]
    stop_reason: str | None
    validity: ScoreValidity | None
    resumable: bool
    run_status: RunStatus | None
    score: ScoreReport | None
    scored: bool = False

    @property
    def accepted(self) -> bool:
        """Return whether the attempt counts for its cell.

        An accepted attempt completed its execution with verified evidence.
        When a scorer decides, its report must exist and be valid; otherwise
        the run's analysis must have completed.
        """
        status = self.run_status
        if status is None or self.status != "completed":
            return False
        if not self.scored:
            return not status.failed
        return (
            status.world_evidence == "verified"
            and status.accounting_evidence in {"verified", "not_required"}
            and self.validity == ScoreValidity.VALID
        )

    def select(self, claim: AttemptClaim, selected: set[tuple[str, str]]) -> bool:
        """Count the first valid attempt in log order, even after rescoring."""
        key = claim.condition, claim.replicate
        if key in selected or not self.accepted:
            return False
        selected.add(key)
        return True

    @property
    def unscored(self) -> bool:
        """Return whether the selected scorer has no report for a completed run.

        The behaviour of such an attempt is complete. Only its analysis is
        missing: the scorer failed during the run, or the study's scorer has
        not yet read it.
        """
        return (
            self.scored
            and self.run_status is not None
            and self.status == "completed"
            and self.run_status.world_evidence == "verified"
            and self.score is None
        )

    @property
    def replaceable(self) -> bool:
        """Return whether a new attempt of the cell may follow this one.

        An attempt that a resume can still finish must be resumed instead. An
        attempt without a status whose working state cannot resume may be
        replaced; the study refuses that while a process still runs it. An
        unscored attempt must be scored instead: a scorer can fail because of
        the behaviour that it reads, so a new attempt would select runs by
        their outcome.
        """
        if self.accepted or self.unscored:
            return False
        return self.status not in _RESUMABLE or not self.resumable


def attempt_outcome(
    directory: Path,
    scorer: ScorerIdentity | None = None,
    *,
    check_resume: bool = True,
    unstarted: bool = False,
) -> AttemptOutcome:
    """Read the outcome of an attempt from its run folder.

    With `scorer`, the report of that scorer version decides; see
    `Study.score`. Without it, the run's own score decides.
    """
    layout = RunLayout(directory)
    manifest = (
        parse_json(
            read_private(layout.inputs, limit=MAX_RUN_MANIFEST_BYTES),
            max_bytes=MAX_RUN_MANIFEST_BYTES,
        )
        if layout.inputs.is_file()
        else None
    )
    # Read the flags shared by all supported manifest formats.
    resumable = isinstance(manifest, dict) and manifest.get("resumable") is True
    scored = scorer is not None or (
        isinstance(manifest, dict) and manifest.get("scorer") is not None
    )
    if not layout.status.is_file():
        # No status: the run never started, or its process still runs, or it
        # stopped without a report. After such a stop, only a running
        # execution with a checkpoint can continue.
        return AttemptOutcome(
            "pending" if unstarted or manifest is not None else "failed",
            None,
            None,
            check_resume and resumable and state_can_resume(layout.database),
            None,
            None,
            scored,
        )
    status = decode_wire_model(
        RunStatus,
        read_private(layout.status, limit=MAX_STATUS_BYTES),
        max_bytes=MAX_STATUS_BYTES,
    )
    if status.execution in {"completed", "failed"}:
        check_run_summary(directory)
    if scorer is not None:
        score = read_score(directory, scorer)
    elif layout.score.is_file():
        score = decode_wire_model(
            ScoreReport,
            read_private(layout.score, limit=MAX_SCORE_BYTES),
            max_bytes=MAX_SCORE_BYTES,
        )
    else:
        score = None
    outcome = (
        ("failed" if status.failed else "pending")
        if status.execution == "not_started"
        else status.execution
    )
    return AttemptOutcome(
        outcome,
        status.stop_reason,
        None if score is None else score.validity,
        resumable,
        status,
        score,
        scored,
    )


def check_assignment(
    directory: Path, study: str, claim: AttemptClaim, vary: tuple[str, ...] = ()
) -> None:
    """Bind the saved run to its condition, replicate and original design."""
    manifest = decode_wire_model(
        RunManifest,
        read_private(RunLayout(directory).inputs, limit=MAX_RUN_MANIFEST_BYTES),
        max_bytes=MAX_RUN_MANIFEST_BYTES,
    )
    run = manifest.run
    if (
        run.execution_id != claim.execution_id
        or run.study != study
        or run.condition != claim.condition
        or run.replicate != claim.replicate
        or run.attempt != claim.attempt
        or run.seed != claim.seed
        or design_digest(manifest, include_pacing=claim.condition_digest is None)
        != claim.design_digest
        or (
            claim.condition_digest is not None
            and condition_digest(manifest, claim.replicate, vary)
            != claim.condition_digest
        )
        or runtime_digest(manifest) != claim.runtime_digest
    ):
        raise ValueError("Run manifest differs from the study attempt")
