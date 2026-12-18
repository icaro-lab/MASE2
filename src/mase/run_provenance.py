"""Check that the saved files agree with the inputs of the run."""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from mase.analysis.io import (
    DEFAULT_TABLE_BUDGET,
    TableBudget,
    check_tables,
    read_tables,
)
from mase.analysis.reports import ReportCheck
from mase.analysis.rows import RunTables
from mase.encoding import JsonValue, parse_json
from mase.evidence import LogReading, Observer, VerifiedWorld, joined
from mase.evidence_types import (
    WORLD_FORMAT,
    WORLD_FORMAT_VERSION,
    InvalidEvidence,
    evidence_model,
    evidence_object,
    evidence_text,
)
from mase.input_errors import InputError, InputReason, RunCheckFailed
from mase.run_artifacts import read_private
from mase.run_checksums import verify_checksums
from mase.run_layout import RunLayout
from mase.run_manifest import MAX_RUN_MANIFEST_BYTES, RunManifest, installed_platform
from mase.run_outcomes import MAX_STATUS_BYTES, RunStatus
from mase.schema_types import decode_wire_model
from mase.schemas import ParticipantMode
from mase.scoring import (
    MAX_SCORE_BYTES,
    ScoreReport,
    ScorerIdentity,
    validate_score_report,
)
from mase.source_archive import verify_sources
from mase.verify.accounting import (
    CheckedLedger,
    LedgerCheck,
    VerifiedAccounting,
    verify_accounting,
    verify_logs,
)
from mase.verify.invariants import InvariantChecker
from mase.verify.world import ReplayItem


@dataclass(frozen=True, slots=True)
class VerifiedRun:
    manifest: RunManifest
    status: RunStatus
    world: VerifiedWorld
    accounting: VerifiedAccounting | None
    tables: RunTables | None
    score: ScoreReport | None
    score_matches_inputs: bool | None
    tables_match_inputs: bool | None
    # None when the caller did not ask for the report check.
    reports_match_inputs: bool | None = None


def has_transcripts(manifest: RunManifest, directory: Path) -> bool:
    """Return whether the run folder must hold participant transcripts.

    A run declares them, or `mase transcripts` wrote them later.
    """
    return manifest.transcripts or (directory / "transcripts").is_dir()


def read_manifest(directory: Path) -> RunManifest:
    return decode_wire_model(
        RunManifest,
        read_private(RunLayout(directory).inputs, limit=MAX_RUN_MANIFEST_BYTES),
        max_bytes=MAX_RUN_MANIFEST_BYTES,
    )


_VERSION = re.compile(r"[0-9A-Za-z.+_-]{1,64}")


def require_build(raw: bytes) -> None:
    """Raise `InputError` when another MASE build made the run.

    The check reads `run.json` before its schema is checked, so a run in an
    older format gets this error and not a schema error. The message names
    the recorded version when it is a plain version string.
    """
    value = parse_json(raw, max_bytes=MAX_RUN_MANIFEST_BYTES)
    platform = value.get("platform") if isinstance(value, dict) else None
    recorded = platform if isinstance(platform, dict) else {}
    if recorded.get("package_digest") == installed_platform().package_digest:
        return
    version = recorded.get("version")
    shown = (
        version
        if isinstance(version, str) and _VERSION.fullmatch(version)
        else "an unknown version"
    )
    raise InputError(
        InputReason.PLATFORM_MISMATCH, f"The run was made by MASE {shown}."
    )


class _Bindings:
    """Check that the world log binds the retained run inputs.

    The checks run during the replay that verifies the log, and a mismatch is
    raised only after that verification succeeds.
    """

    def __init__(self, manifest: RunManifest, manifest_digest: str) -> None:
        self.manifest = manifest
        self.digest = manifest_digest
        self.problem: str | None = None
        self.configured = False
        self.bound = False
        self.stop_reason: str | None = None

    def observe(self, item: ReplayItem) -> None:
        event = item[0]
        kind = event["kind"]
        payload = evidence_object(event["payload"])
        problem = None
        if kind == "execution.created" and payload["actions"] != self.manifest.actions:
            problem = "World actions differ from the retained bindings"
        elif kind == "execution.bound":
            self.bound = True
            if payload != {"manifest_digest": self.digest}:
                problem = "World refers to another run input file"
        elif kind == "execution.configured":
            self.configured = True
            if payload != self.manifest.settings.model_dump(mode="json"):
                problem = "Runner settings differ from the run inputs"
        elif kind == "execution.stopped":
            self.stop_reason = evidence_text(payload["reason"])
        elif (
            kind == "execution.checkpoint" and payload["manifest_digest"] != self.digest
        ):
            problem = "Checkpoint refers to another run input file"
        if self.problem is None:
            self.problem = problem

    def check(self) -> None:
        if self.problem is not None:
            raise RunCheckFailed(self.problem)
        if not self.configured or not self.bound:
            raise RunCheckFailed("World has no retained runner settings")

    def check_status(
        self,
        status: RunStatus,
        world: VerifiedWorld,
        accounting: VerifiedAccounting | None,
    ) -> None:
        """Compare derived status fields with the original retained evidence."""
        counts = world.verification
        decisions = {
            name: count
            for name, count in (
                ("completed", counts.decisions_completed),
                ("failed", counts.decisions_failed),
                ("unknown", counts.decisions_unknown),
                ("interrupted", counts.decisions_interrupted),
            )
            if count
        }
        if (
            status.stop_reason != self.stop_reason
            or status.rounds_completed != counts.rounds_completed
            or status.decisions != decisions
        ):
            raise RunCheckFailed("Run status differs from the world evidence")
        expected = (
            (0, 0, 0)
            if accounting is None
            else (
                accounting.cost_nanodollars,
                accounting.unresolved,
                accounting.unresolved_cost_nanodollars,
            )
        )
        if (
            status.cost_nanodollars,
            status.unresolved_accounting,
            status.unresolved_cost_nanodollars,
        ) != expected:
            raise RunCheckFailed("Run status differs from the accounting evidence")


def _observers(*items: Observer | None) -> Observer:
    """Return one observer that calls each given observer in order."""
    observers = [item for item in items if item is not None]

    def every(item: ReplayItem) -> None:
        for observer in observers:
            observer(item)

    return every


def verify_run(
    directory: Path,
    *,
    accounting_path: Path | None = None,
    check_reports: bool = True,
    table_budget: TableBudget | None = DEFAULT_TABLE_BUDGET,
    observe: Observer | None = None,
) -> VerifiedRun:
    """Check files, source contents, evidence, and saved report bindings.

    With `check_reports`, rebuild the transcripts and document diffs from the
    verified logs and compare their bytes with the retained files. Selecting
    a later accounting revision exposes report-input mismatches.
    Verification does not execute project scorers or prove their methods.

    `table_budget` bounds the table rows that the result holds. None checks
    every table file by streaming and keeps no rows. `observe` receives each
    world event with its derived view content during the one replay that
    verifies the world log; see `verify_world`.
    """
    layout = RunLayout(directory)
    verify_checksums(directory)
    raw = read_private(layout.inputs, limit=MAX_RUN_MANIFEST_BYTES)
    # Verification rebuilds model input with the platform code, so another
    # build can report a false violation.
    require_build(raw)
    manifest = decode_wire_model(RunManifest, raw, max_bytes=MAX_RUN_MANIFEST_BYTES)
    if verify_sources(manifest.source_directory(directory)) != manifest.sources.root:
        raise RunCheckFailed("Project source differs from the run inputs")
    status = decode_wire_model(
        RunStatus,
        read_private(layout.status, limit=MAX_STATUS_BYTES),
        max_bytes=MAX_STATUS_BYTES,
    )
    check = (
        ReportCheck(transcripts=has_transcripts(manifest, directory))
        if check_reports and status.analysis == "completed"
        else None
    )
    selected = accounting_path or layout.accounting
    if accounting_path is not None and not selected.exists():
        raise RunCheckFailed("Selected accounting revision is unavailable")
    bindings = _Bindings(manifest, hashlib.sha256(raw).hexdigest())
    world, accounting = verify_logs(
        layout.world,
        selected if selected.exists() else None,
        observe=_observers(
            bindings.observe, None if check is None else check.observe, observe
        ),
    )
    if not manifest.declares(world.execution):
        raise RunCheckFailed("World configuration differs from the run inputs")
    bindings.check()
    if world.verification.accounting_required and accounting is None:
        raise RunCheckFailed("Provider accounting is required")
    original_accounting = accounting
    if accounting_path is not None and selected != layout.accounting:
        # A later ledger leaves the saved status bound to its original ledger.
        original_accounting = (
            verify_accounting(world, layout.accounting)
            if layout.accounting.exists()
            else None
        )
    bindings.check_status(status, world, original_accounting)
    selected_digest = None if accounting is None else accounting.digest
    retained = (layout.tables / "manifest.json").is_file()
    tables = (
        read_tables(layout.tables, table_budget)
        if retained and table_budget is not None
        else None
    )
    table_manifest = (
        check_tables(layout.tables) if retained and table_budget is None else None
    )
    if status.analysis == "completed" and not retained:
        raise RunCheckFailed("Completed analysis requires retained tables")
    if (
        status.analysis == "completed"
        and manifest.scorer is not None
        and not layout.score.is_file()
    ):
        raise RunCheckFailed("Completed scoring requires a retained score")
    binding = tables or table_manifest
    tables_match = (
        None
        if binding is None
        else (
            binding.world_digest == world.world_digest
            and binding.accounting_digest == selected_digest
        )
    )
    score = None
    score_matches: bool | None = None
    if layout.score.is_file():
        score = decode_wire_model(
            ScoreReport,
            read_private(layout.score, limit=MAX_SCORE_BYTES),
            max_bytes=MAX_SCORE_BYTES,
        )
        if manifest.scorer is None:
            raise RunCheckFailed("Score has no declared scorer")
        identity = evidence_model(ScorerIdentity, manifest.scorer)
        validate_score_report(
            world, identity, score, accounting_digest=score.accounting_digest
        )
        score_matches = score.accounting_digest == selected_digest
    # Scores made after the run, one per scorer version; see `score_run`.
    for path in sorted(layout.scores.iterdir()) if layout.scores.is_dir() else ():
        later = decode_wire_model(
            ScoreReport,
            read_private(path, limit=MAX_SCORE_BYTES),
            max_bytes=MAX_SCORE_BYTES,
        )
        if path.name != f"{later.scorer_id}@{later.scorer_version}.json":
            raise RunCheckFailed("A later score file is not named by its scorer")
        validate_score_report(
            world,
            ScorerIdentity(scorer_id=later.scorer_id, version=later.scorer_version),
            later,
            accounting_digest=later.accounting_digest,
        )
        score_matches = (
            score_matches is not False and later.accounting_digest == selected_digest
        )
    reports = None if check is None else check.matches(world, accounting, directory)
    if accounting_path is None and (score_matches is False or tables_match is False):
        raise RunCheckFailed("Saved analysis refers to other evidence inputs")
    if accounting_path is None and reports is False:
        raise RunCheckFailed("Saved transcripts or document diffs differ from the logs")
    return VerifiedRun(
        manifest,
        status,
        world,
        accounting,
        tables,
        score,
        score_matches,
        tables_match,
        reports,
    )


@dataclass(frozen=True, slots=True)
class CheckedEvidence:
    """Name the evidence that `check_evidence` checked."""

    world_digest: str
    world_events: int
    accounting_digest: str | None
    accounting_events: int
    # Known charges plus the reservations of unresolved requests.
    cost_nanodollars: int
    # Requests whose charge is not known, and the cost that they reserve.
    unresolved: int
    unresolved_cost_nanodollars: int
    tables_match_inputs: bool | None


def check_evidence(directory: Path) -> CheckedEvidence:
    """Check a run's evidence with any build that reads its formats.

    The check covers the checksums, the project source, the hash chain of each
    log, the independent world invariants, the run inputs that the world log
    declares, the provider requests with their reservations, charges, and
    budgets, the binding of the accounting log to the world log, and the
    binding of the tables to both logs. It does not replay the world rules or
    rebuild model requests: those checks need the build that made the run,
    through `verify_run`. Raise `RunCheckFailed`, `InvalidEvidence`, or
    `InvariantViolation` when a check fails.
    """
    return _checked_evidence(directory)[0]


def checked_requests(directory: Path) -> tuple[CheckedLedger | None, dict[str, str]]:
    """Run `check_evidence`, then return the checked accounting and the names.

    The accounting holds each request record and its retained bodies; the
    names map each participant ID to its name. The accounting is None for a
    run without an accounting log.
    """
    _, ledger, names = _checked_evidence(directory)
    return ledger, names


def _checked_evidence(
    directory: Path,
) -> tuple[CheckedEvidence, CheckedLedger | None, dict[str, str]]:
    layout = RunLayout(directory)
    verify_checksums(directory)
    manifest = read_manifest(directory)
    if verify_sources(manifest.source_directory(directory)) != manifest.sources.root:
        raise RunCheckFailed("Project source differs from the run inputs")
    if not layout.accounting.exists() and any(
        item.mode in {ParticipantMode.LIVE, ParticipantMode.CONTROLLED}
        for item in manifest.spec.participants
    ):
        raise RunCheckFailed("Provider accounting is required")
    world = LogReading(
        layout.world,
        WORLD_FORMAT,
        WORLD_FORMAT_VERSION,
        {"execution_id", "format", "frontier", "version"},
    )
    invariants = InvariantChecker()
    ledger: LedgerCheck | None = None
    last: dict[str, JsonValue] | None = None
    for event in joined(world.events()):
        invariants.event(event)
        if ledger is None and layout.accounting.exists():
            ledger = LedgerCheck(layout.accounting, world.frontier)
        if ledger is not None:
            ledger.event(event, invariants.spec)
        last = event
    invariants.finish()
    if last is None or last["kind"] != "execution.frozen":
        raise InvalidEvidence("World log must end in a frozen execution.")
    snapshot = world.snapshot()
    if snapshot.frontier != world.frontier:
        raise InvalidEvidence("World log length differs from its frontier.")
    if evidence_text(world.header["execution_id"]) != str(manifest.run.execution_id):
        raise RunCheckFailed("World log belongs to another run")
    if invariants.spec is None or not manifest.declares(invariants.spec):
        raise RunCheckFailed("World configuration differs from the run inputs")
    world_digest = snapshot.marks[-1][1]
    checked = None if ledger is None else ledger.finish(world_digest)
    accounting_digest = None if checked is None else checked.digest
    tables_match: bool | None = None
    if (layout.tables / "manifest.json").is_file():
        tables = check_tables(layout.tables)
        tables_match = (
            tables.world_digest == world_digest
            and tables.accounting_digest == accounting_digest
        )
        if not tables_match:
            raise RunCheckFailed("Saved analysis refers to other evidence inputs")
    evidence = CheckedEvidence(
        world_digest,
        snapshot.frontier,
        accounting_digest,
        0 if checked is None else checked.frontier,
        0 if checked is None else checked.cost_nanodollars,
        0 if checked is None else checked.unresolved,
        0 if checked is None else checked.unresolved_cost_nanodollars,
        tables_match,
    )
    return (
        evidence,
        checked,
        {str(item.participant_id): item.name for item in invariants.spec.participants},
    )
