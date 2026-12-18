"""Load typed analysis tables from verified local runs."""

from __future__ import annotations

import csv
import io
from collections.abc import Iterator
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast
from uuid import UUID

from mase.analysis.io import (
    DEFAULT_TABLE_BUDGET,
    TableBudget,
    read_tables,
    stream_table,
)
from mase.analysis.rows import TABLE_TYPES, RunTables, TableRow, dataframe_constructor
from mase.encoding import JsonValue, parse_json
from mase.input_errors import RunCheckFailed
from mase.run_artifacts import private_digest, read_private
from mase.run_checksums import verify_checksums
from mase.run_layout import RunLayout, RunPath, local_name, run_directory
from mase.run_manifest import MAX_RUN_MANIFEST_BYTES, installed_platform
from mase.run_provenance import check_evidence, read_manifest, verify_run
from mase.schema_types import ExecutionId
from mase.scoring import ScoreValidity
from mase.source_archive import verify_sources
from mase.study.attempts import (
    attempt_outcome,
    check_assignment,
    check_run_folders,
    read_log,
)
from mase.study.index_schema import FORMAT_1_INDEX_COLUMNS, study_row
from mase.study.index_schema import StudyRunRow as StudyRunRow
from mase.study.index_schema import StudyRunStatus as StudyRunStatus
from mase.study.plan import MAX_SUMMARY_BYTES, in_plan

if TYPE_CHECKING:
    from mase.application import RunResult
    from mase.study.study import Study


@dataclass(frozen=True, slots=True)
class StudyRun:
    """Pair a study index row with its verified tables, when available."""

    row: StudyRunRow
    tables: RunTables | None
    replaced_pending: bool = False


@dataclass(frozen=True, slots=True)
class ConditionCount:
    """Count the cells, attempts, and accepted attempts of one condition."""

    condition: str
    cells: int
    attempts: int
    accepted: int

    @property
    def missing(self) -> int:
        """Return the cells without an accepted attempt."""
        return self.cells - self.accepted


@dataclass(frozen=True, slots=True)
class StudyTables:
    """Hold study attempts and the verified tables for each retained run."""

    runs: tuple[StudyRun, ...]
    counts: tuple[ConditionCount, ...] = ()

    def to_pandas(self) -> dict[str, object]:
        """Return run and table DataFrames through the optional pandas package."""
        constructor = dataframe_constructor()
        frames: dict[str, object] = {
            "runs": constructor(
                [asdict(item.row) for item in self.runs],
                columns=[item.name for item in fields(StudyRunRow)],
            )
        }
        for name, row_type in TABLE_TYPES.items():
            columns = (
                "execution_id",
                "condition",
                "replicate",
                "attempt",
                *(
                    "request_attempt" if item.name == "attempt" else item.name
                    for item in fields(row_type)
                ),
            )
            records: list[tuple[object, ...]] = []
            for item in self.runs:
                if item.tables is None:
                    continue
                run = item.row
                identity = (
                    str(run.execution_id),
                    run.condition,
                    run.replicate,
                    run.attempt,
                )
                table_rows = cast(tuple[TableRow, ...], getattr(item.tables, name))
                records.extend((*identity, *asdict(row).values()) for row in table_rows)
            frames[name] = constructor(records, columns=columns)
        return frames


type Verification = Literal["full", "evidence", "files"]


def load(
    directory: RunPath | RunResult,
    *,
    verification: Verification = "full",
    table_budget: TableBudget = DEFAULT_TABLE_BUDGET,
) -> RunTables:
    """Verify a retained run and load its typed tables.

    `"full"` verifies the evidence with this MASE build; a run of another
    build raises `InputError` that names the recorded version. `"evidence"`
    runs `check_evidence`: every check that does not depend on the build that
    made the run. `"files"` checks `checksums.sha256` and the table manifest
    only. The result's `verification` names the level.

    `table_budget` bounds the table bytes that the load reads into memory:
    1 GiB for one table and 4 GiB in total by default. A larger run raises
    `TableIOError` before it reads; raise the budget, or use `iter_rows`.
    """
    directory = run_directory(directory)
    if verification == "files":
        verify_checksums(directory)
        tables_directory = RunLayout(directory).tables
        if not (tables_directory / "manifest.json").is_file():
            raise ValueError("The run has no analysis tables")
        return replace(
            read_tables(tables_directory, table_budget), verification="files"
        )
    if verification == "evidence":
        check_evidence(directory)
        tables_directory = RunLayout(directory).tables
        if not (tables_directory / "manifest.json").is_file():
            raise ValueError("The run has no analysis tables")
        return replace(
            read_tables(tables_directory, table_budget), verification="evidence"
        )
    if verification != "full":
        raise ValueError('Verification is "full", "evidence", or "files"')
    if _verified_before(directory):
        return read_tables(RunLayout(directory).tables, table_budget)
    verified = verify_run(directory, check_reports=False, table_budget=table_budget)
    if verified.tables is None:
        raise ValueError("The run has no analysis tables")
    _remember(directory)
    return verified.tables


# Runs that this process verified in full, by folder, checksum manifest, and
# build. The manifest binds every file of the run folder.
_VERIFIED: dict[tuple[str, str, str], None] = {}
_MAX_VERIFIED = 256


def _remember(directory: Path) -> None:
    _VERIFIED[_identity(directory)] = None
    if len(_VERIFIED) > _MAX_VERIFIED:
        _VERIFIED.pop(next(iter(_VERIFIED)), None)


def _identity(directory: Path) -> tuple[str, str, str]:
    return (
        str(directory.resolve()),
        private_digest(directory / "checksums.sha256"),
        installed_platform().package_digest,
    )


def _verified_before(directory: Path) -> bool:
    """Return whether this process verified the same files with the installed package.

    The files are checked against their checksums again, and the project
    source, which a study keeps outside the run folder, against its index.
    """
    if _identity(directory) not in _VERIFIED:
        return False
    verify_checksums(directory)
    manifest = read_manifest(directory)
    if verify_sources(manifest.source_directory(directory)) != manifest.sources.root:
        raise RunCheckFailed("Project source differs from the run inputs")
    return True


def iter_rows(
    directory: RunPath | RunResult,
    table: str,
    *,
    verification: Verification = "full",
) -> Iterator[TableRow]:
    """Verify a run, then yield the typed rows of one table without a budget.

    Rows are read one at a time, so a table of any size streams. The file's
    digest and row count are checked against the table manifest when the
    stream ends. `verification` works as in `load`.
    """
    directory = run_directory(directory)
    if verification == "files":
        verify_checksums(directory)
    elif verification == "evidence":
        check_evidence(directory)
    elif verification == "full":
        if not _verified_before(directory):
            verify_run(directory, check_reports=False, table_budget=None)
            _remember(directory)
    else:
        raise ValueError('Verification is "full", "evidence", or "files"')
    tables_directory = RunLayout(directory).tables
    if not (tables_directory / "manifest.json").is_file():
        raise ValueError("The run has no analysis tables")
    yield from stream_table(tables_directory, table)


def _recorded_run(directory: Path) -> dict[str, JsonValue]:
    """Return the run identity of `run.json` without its schema check.

    The run identity uses the same fields across file formats.
    """
    value = parse_json(
        read_private(RunLayout(directory).inputs, limit=MAX_RUN_MANIFEST_BYTES),
        max_bytes=MAX_RUN_MANIFEST_BYTES,
    )
    run = value.get("run") if isinstance(value, dict) else None
    if not isinstance(run, dict):
        raise ValueError("Run manifest has no run identity")
    return run


def load_study(
    study: Study,
    *,
    attempts: Literal["accepted", "all"] = "accepted",
    verification: Verification = "full",
    table_budget: TableBudget = DEFAULT_TABLE_BUDGET,
) -> StudyTables:
    """Read the study's attempts and load tables for runs that retained them.

    With `attempts="accepted"`, the result holds the accepted attempt of each
    cell; `"all"` also holds failed, invalid, and replaced attempts.
    `StudyTables.counts` always counts every cell and attempt. `verification`
    and `table_budget` apply to each run as in `load`. With `"full"`, a run
    made by another MASE build stops the load with an error that names the
    recorded version.
    """
    return _study_tables(study, attempts, verification, table_budget)


def verify_study(study: Study) -> StudyTables:
    """Verify every file, keeping only the summary of each attempt."""
    return _study_tables(study, "all", "full", None)


def _study_tables(
    study: Study,
    attempts: Literal["accepted", "all"],
    verification: Verification,
    table_budget: TableBudget | None,
) -> StudyTables:
    study = type(study).read(study.directory)
    runs = (
        _format_1_runs(study, verification, table_budget)
        if study.info.schema_version == 1
        else _attempt_runs(study, verification, table_budget)
    )
    planned = dict(study.info.plan)
    counts: dict[str, tuple[set[str], int, int]] = {
        name: (set(), 0, 0) for name in planned
    }
    for item in runs:
        cells, total, accepted = counts.get(item.row.condition, (set[str](), 0, 0))
        count = planned.get(item.row.condition, 0)
        label = item.row.replicate
        if not in_plan(label, count):
            cells.add(label)
        counts[item.row.condition] = (
            cells,
            total + 1,
            accepted + int(item.row.accepted),
        )
    return StudyTables(
        tuple(item for item in runs if attempts == "all" or item.row.accepted),
        tuple(
            ConditionCount(
                condition, planned.get(condition, 0) + len(cells), total, accepted
            )
            for condition, (cells, total, accepted) in counts.items()
        ),
    )


def _attempt_runs(
    study: Study, verification: Verification, table_budget: TableBudget | None
) -> list[StudyRun]:
    """Load the attempts of a format 2 study from its checked attempt log."""
    loaded: list[StudyRun] = []
    log = read_log(study.directory)
    check_run_folders(study.directory, log.claims)
    scorer = log.scorer
    selected: set[tuple[str, str]] = set()
    replaced = {
        c.replaces.execution_id
        for c in log.claims
        if c.replaces and c.replaces.status == "pending"
    }
    for claim in log.claims:
        directory = study.directory / claim.path
        retained_run = _exists(RunLayout(directory).inputs)
        if retained_run:
            check_assignment(directory, study.info.id, claim, study.info.vary)
        outcome = attempt_outcome(
            directory,
            scorer,
            check_resume=False,
            unstarted=claim.execution_id in log.unstarted,
        )
        if outcome.status == "completed" and not retained_run:
            raise ValueError("Completed study run has no retained manifest")
        # An attempt without a status published no outcome: its process still
        # runs, or it stopped during its export. Its files can be incomplete,
        # so the load reads none of them.
        tables = (
            None
            if outcome.run_status is None
            else _run_tables(directory, retained_run, verification, table_budget)
        )
        row = study_row(directory, claim, outcome, selected)
        loaded.append(StudyRun(row, tables, claim.execution_id in replaced))
    return loaded


def _exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _run_tables(
    directory: Path,
    retained_run: bool,
    verification: Verification,
    table_budget: TableBudget | None,
) -> RunTables | None:
    """Load a run's tables, or check its terminal evidence when it has none."""
    table_manifest_path = RunLayout(directory).tables / "manifest.json"
    if _exists(table_manifest_path) and not retained_run:
        raise ValueError("Retained analysis tables have no run manifest")
    if table_manifest_path.is_file() and table_budget is not None:
        return load(directory, verification=verification, table_budget=table_budget)
    if retained_run and (
        table_manifest_path.is_file() or RunLayout(directory).world.is_file()
    ):
        # A failed analysis can leave verified terminal logs without tables.
        if verification == "full":
            verify_run(directory, check_reports=False, table_budget=None)
        elif verification == "evidence":
            check_evidence(directory)
        elif verification == "files":
            verify_checksums(directory)
        else:
            raise ValueError('Verification is "full", "evidence", or "files"')
    return None


def _format_1_runs(
    study: Study, verification: Verification, table_budget: TableBudget | None
) -> list[StudyRun]:
    """Load a format 1 study from its `runs.csv` index: one run for each cell."""
    index = study.directory / "runs.csv"
    if not _exists(index):
        return []
    raw = read_private(index, limit=MAX_SUMMARY_BYTES).decode("utf-8")
    reader = csv.DictReader(io.StringIO(raw))
    if reader.fieldnames != list(FORMAT_1_INDEX_COLUMNS):
        raise ValueError("Study index columns are invalid")
    loaded: list[StudyRun] = []
    executions: set[ExecutionId] = set()
    assignments: set[tuple[str, str]] = set()
    for values in reader:
        if None in values or any(value is None for value in values.values()):
            raise ValueError("Study index contains an incomplete row")
        condition = local_name(values["condition"])
        replicate = local_name(values["replicate"])
        expected_path = f"runs/{condition}/{replicate}"
        if values["path"] != expected_path:
            raise ValueError("Study index contains an invalid run path")
        try:
            execution_id = ExecutionId(UUID(values["execution_id"]))
        except ValueError as exc:
            raise ValueError("Study index contains an invalid execution ID") from exc
        if execution_id in executions or (condition, replicate) in assignments:
            raise ValueError("Study index contains a duplicate run assignment")
        executions.add(execution_id)
        assignments.add((condition, replicate))
        status = values["status"]
        if status not in (
            "pending",
            "completed",
            "failed",
            "interrupted",
            "paused",
            "suspended",
            "blocked",
        ):
            raise ValueError("Study index contains an invalid run status")
        validity = values["validity"] or None
        if validity is not None:
            try:
                validity = ScoreValidity(validity)
            except ValueError as exc:
                raise ValueError(
                    "Study index contains an invalid score validity"
                ) from exc
        run_row = StudyRunRow(
            condition=condition,
            replicate=replicate,
            execution_id=execution_id,
            seed=_optional_int(values["seed"]),
            status=status,
            stop_reason=values["stop_reason"] or None,
            rounds_completed=_optional_int(values["rounds_completed"]),
            decisions_completed=_optional_int(values["decisions_completed"]),
            decisions_failed=_optional_int(values["decisions_failed"]),
            decisions_unknown=_optional_int(values["decisions_unknown"]),
            cost_nanodollars=_optional_int(values["cost_nanodollars"]),
            useful_completion=_optional_bool(values["useful_completion"]),
            validity=validity,
            started_at=values["started_at"] or None,
            ended_at=values["ended_at"] or None,
            path=expected_path,
            error_type=values["error_type"] or None,
        )
        directory = study.directory / expected_path
        retained_run = _exists(directory / "run.json")
        if status == "completed" and not retained_run:
            raise ValueError("Completed study run has no retained manifest")
        if retained_run:
            identity = _recorded_run(directory)
            if (
                identity.get("execution_id") != str(execution_id)
                or identity.get("study") != study.info.id
                or identity.get("condition") != condition
                or identity.get("replicate") != replicate
                or identity.get("seed") != run_row.seed
            ):
                raise ValueError("Run manifest differs from the study index")
        tables = _run_tables(directory, retained_run, verification, table_budget)
        outcome = attempt_outcome(directory, check_resume=False)
        run_row = replace(run_row, accepted=outcome.accepted)
        if retained_run and outcome.run_status is not None:
            run_row = run_row.with_outcome(directory, outcome)
        loaded.append(StudyRun(run_row, tables))
    return loaded


def _optional_int(value: str) -> int | None:
    if not value:
        return None
    try:
        result = int(value)
    except ValueError as exc:
        raise ValueError("Study index contains an invalid integer") from exc
    if result < 0:
        raise ValueError("Study index contains a negative integer")
    return result


def _optional_bool(value: str) -> bool | None:
    if not value:
        return None
    if value not in {"true", "false"}:
        raise ValueError("Study index contains an invalid boolean")
    return value == "true"
