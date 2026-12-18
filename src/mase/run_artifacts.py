"""Retain private run outputs and separate execution from analysis failure."""

import hashlib
import os
import stat
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from mase.encoding import canonical_bytes
from mase.input_errors import InputFileMissing
from mase.run_outcomes import (
    MAX_FAILURES,
    AccountingOutcome,
    AnalysisOutcome,
    EvidenceOutcome,
    ExecutionOutcome,
    FailureReference,
    FailureStage,
    PacingSummary,
    RunStatus,
    StageTimings,
    capture_failure,
)
from mase.schema_types import ExecutionId

WORLD_FILENAME = "world.jsonl"
ACCOUNTING_FILENAME = "accounting.jsonl"


def private_digest(path: Path) -> str:
    """Return the SHA-256 digest of a regular artifact without following a link."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError as error:
        raise InputFileMissing() from error
    hasher = hashlib.sha256()
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Artifact must be a regular file")
        while chunk := stream.read(1024 * 1024):
            hasher.update(chunk)
    return hasher.hexdigest()


def read_private(path: Path, *, limit: int) -> bytes:
    """Read a bounded regular artifact without following a file symlink."""
    if type(limit) is not int or limit < 1:
        raise ValueError("Artifact read limit must be a positive integer")
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError as error:
        raise InputFileMissing() from error
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Artifact must be a regular file")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Artifact exceeds its read limit")
    return raw


type ArtifactContent = bytes | Callable[[BinaryIO], object]


def write_private(path: Path, content: ArtifactContent) -> None:
    """Create a private artifact without replacing an earlier result.

    Supply bytes, or a callable that writes the content to a binary stream.
    """
    _publish(path, content, accept_identical=False)


def write_export(
    path: Path,
    content: ArtifactContent,
    *,
    check: Callable[[Path], object] | None = None,
) -> None:
    """Create a private export, or accept an existing private file with equal bytes.

    When `check` is given, it reads the complete temporary file before the export
    appears at `path`. An exception from `check` leaves `path` unchanged.
    """
    _publish(path, content, accept_identical=True, check=check)


def _publish(
    path: Path,
    content: ArtifactContent,
    *,
    accept_identical: bool,
    check: Callable[[Path], object] | None = None,
) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=".mase-output-", dir=path.parent)
    failure: Exception | KeyboardInterrupt | None = None
    try:
        with os.fdopen(descriptor, "wb") as stream:
            if isinstance(content, bytes):
                stream.write(content)
            else:
                content(stream)
            stream.flush()
            os.fsync(stream.fileno())
        if check is not None:
            check(Path(temporary))
        try:
            # A hard link publishes complete bytes and refuses an existing file.
            os.link(temporary, path)
        except FileExistsError:
            if not accept_identical:
                raise
            _require_identical(path, private_digest(Path(temporary)))
            return
    except (Exception, KeyboardInterrupt) as error:
        failure = error
        raise
    finally:
        try:
            os.unlink(temporary)
        except OSError as cleanup:
            if failure is not None:
                raise failure from cleanup
            raise
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _require_identical(path: Path, expected: str) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    hasher = hashlib.sha256()
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
        ):
            raise ValueError("Existing export must be a regular file with mode 0600.")
        while chunk := stream.read(1024 * 1024):
            hasher.update(chunk)
    if hasher.hexdigest() != expected:
        raise ValueError("Existing export has different content.")


class RunStatusUnavailable(OSError):
    """Report that the run could not retain its final status."""

    def __init__(self, status: RunStatus) -> None:
        super().__init__("Run status could not be retained")
        self.status = status


def replace_file(temporary: Path, path: Path) -> None:
    """Atomically move a written private file over a mutable private report.

    The caller writes and syncs `temporary` in the folder of `path`.
    """
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise ValueError("Report must be a private regular file")
    os.replace(temporary, path)
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def replace_private(path: Path, content: ArtifactContent) -> None:
    """Atomically replace a mutable private report after validating its path."""
    descriptor, temporary = tempfile.mkstemp(prefix=".mase-output-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            if isinstance(content, bytes):
                stream.write(content)
            else:
                content(stream)
            stream.flush()
            os.fsync(stream.fileno())
        replace_file(Path(temporary), path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@dataclass(slots=True)
class RunArtifacts:
    """Own status and protected diagnostics for one application invocation."""

    directory: Path
    execution_id: ExecutionId
    accounting_required: bool = False
    execution: ExecutionOutcome = "not_started"
    world_evidence: EvidenceOutcome = "missing"
    accounting_evidence: AccountingOutcome = "not_required"
    analysis: AnalysisOutcome = "unavailable"
    current_stage: FailureStage = "initialize"
    failures: list[FailureReference] = field(default_factory=list[FailureReference])
    elapsed_seconds: float = 0.0
    started_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    stop_reason: str | None = None
    rounds_completed: int = 0
    decisions: dict[str, int] = field(default_factory=dict[str, int])
    cost_nanodollars: int = 0
    unresolved_accounting: int = 0
    unresolved_cost_nanodollars: int = 0
    remaining_seconds: float | None = None
    pacing: PacingSummary | None = None
    # Seconds by stage; see `StageTimings`.
    timings: dict[str, float] = field(default_factory=dict[str, float])

    def __post_init__(self) -> None:
        if self.accounting_required:
            self.accounting_evidence = "missing"

    def record(self, error: BaseException, stage: FailureStage) -> None:
        if len(self.failures) >= MAX_FAILURES:
            return
        diagnostic = capture_failure(error, stage, execution_id=self.execution_id)
        content = canonical_bytes(diagnostic.model_dump(mode="json"))
        identity = hashlib.sha256(content).hexdigest()
        path = self.directory / "diagnostics"
        path.mkdir(mode=0o700, exist_ok=True)
        reference = FailureReference(
            stage=stage,
            error_type=diagnostic.exceptions[0].error_type,
            diagnostic_digest=identity,
        )
        self.failures.append(reference)
        write_export(path / f"{identity}.json", content)

    def status(self) -> RunStatus:
        return RunStatus(
            failed=bool(self.failures),
            error_type=self.failures[0].error_type if self.failures else None,
            elapsed_seconds=self.elapsed_seconds,
            execution=self.execution,
            world_evidence=self.world_evidence,
            accounting_evidence=self.accounting_evidence,
            analysis=self.analysis,
            failures=tuple(self.failures),
            stop_reason=self.stop_reason,
            started_at=self.started_at,
            ended_at=datetime.now(UTC).isoformat(),
            rounds_completed=self.rounds_completed,
            decisions=self.decisions,
            cost_nanodollars=self.cost_nanodollars,
            unresolved_accounting=self.unresolved_accounting,
            unresolved_cost_nanodollars=self.unresolved_cost_nanodollars,
            remaining_seconds=self.remaining_seconds,
            pacing=self.pacing,
            timings=StageTimings.model_validate(self.timings) if self.timings else None,
        )

    def save_status(self) -> RunStatus:
        status = self.status()
        try:
            replace_private(
                self.directory / "status.json",
                canonical_bytes(status.model_dump(mode="json")),
            )
        except OSError as exc:
            raise RunStatusUnavailable(status) from exc
        return status
