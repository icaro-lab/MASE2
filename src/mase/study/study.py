"""Assign study cells to runs, keep every attempt, and summarize the study.

A cell is one condition and one replicate. Each run of a cell is an attempt.
The study folder contains:

- `study.json`: the study identity and its replacement rule, fixed at creation.
- `attempts.jsonl`: one claim for each attempt, append-only and hash-chained.
- `runs.csv`: a summary for people, rebuilt from the claims and the runs.
- `parallel.json`: request limits and totals for the latest parallel session.

Each run folder keeps its own outcome. Every run of a study uses the runtime
of its first run: the same platform and run settings. A new attempt of a cell
needs the same design as the cell's first attempt, and is allowed only while
no attempt of the cell is accepted and the last one can neither resume nor be
scored, and no process still runs it. `Study.score` scores every completed
attempt with one scorer version; from then on, that scorer's reports decide
acceptance.
"""

from __future__ import annotations

import asyncio
import csv
import fcntl
import io
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from contextvars import copy_context
from dataclasses import dataclass, replace
from functools import partial
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from mase.agents.steps import ModelTransport
from mase.application import (
    PreparedRun,
    RunRequest,
    RunResult,
    TransportFactory,
    execute_prepared,
    finish_work,
    open_transports,
    prepare_execution,
    resume_application_async,
    transport_map,
)
from mase.checkpoints import runner_active
from mase.encoding import canonical_bytes, parse_json
from mase.input_errors import RunCheckFailed
from mase.provider import ProviderJournal
from mase.provider_schemas import usage_contribution
from mase.provider_types import DispatchState
from mase.request_pool import StudyRequests
from mase.run_artifacts import read_private, replace_private, write_private
from mase.run_layout import RunLayout, local_name
from mase.run_manifest import (
    RunManifest,
    condition_digest,
    design_digest,
    installed_platform,
    runtime_digest,
    utc_now,
)
from mase.run_scores import score_run
from mase.schema_types import (
    MAX_SAFE_INTEGER,
    ExecutionId,
    decode_wire_model,
)
from mase.scoring import ScorerIdentity
from mase.storage import Store
from mase.study.attempts import (
    ATTEMPTS_FILE,
    AttemptClaim,
    AttemptOutcome,
    ReplacedAttempt,
    StudyLog,
    StudyScored,
    append_attempt,
    append_scored,
    append_start,
    attempt_outcome,
    attempt_path,
    check_assignment,
    check_run_folders,
    read_log,
)
from mase.study.index_schema import STUDY_INDEX_COLUMNS, study_row
from mase.study.plan import (
    DEFAULT_MAX_ATTEMPTS,
    MAX_STUDY_BYTES,
    MAX_SUMMARY_BYTES,
    STUDY_FORMAT,
    in_plan,
    metadata_bytes,
    plan_for,
)
from mase.study.plan import StudyInfo as StudyInfo

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator, Mapping, Sequence

    from mase.application import ScorerCallback


type _Cell = tuple[str, str]
type _History = dict[_Cell, tuple[AttemptClaim, AttemptOutcome | None]]
type _Job = tuple[PreparedRun, AttemptClaim | None, bool]


class StudyRefused(ValueError):
    """Report that the study rules do not allow an attempt."""


@dataclass(frozen=True, slots=True)
class Study:
    directory: Path
    info: StudyInfo

    @classmethod
    def read(cls, directory: str | Path) -> Study:
        """Open an existing study without creating a folder or writing any files."""
        root = Path(directory)
        if root.is_symlink() or not root.is_dir():
            raise RunCheckFailed(
                "Select an existing study folder containing study.json."
            )
        if (root / "run.json").exists():
            raise RunCheckFailed(
                "This is a run. Use mase verify-run or select the study folder."
            )
        path = root / "study.json"
        if not path.is_file() or path.is_symlink():
            raise RunCheckFailed("The study folder needs a regular study.json file.")
        try:
            info = decode_wire_model(
                StudyInfo,
                read_private(path, limit=MAX_STUDY_BYTES),
                max_bytes=MAX_STUDY_BYTES,
            )
        except (ValueError, OSError) as exc:
            raise RunCheckFailed(
                "Cannot read study.json. Check the original study files."
            ) from exc
        if info.id != local_name(root.name):
            raise RunCheckFailed(
                "The folder name differs from the study ID. Restore the original folder name."
            )
        return cls(root, info)

    @classmethod
    def open(
        cls,
        directory: str | Path,
        *,
        description: str | None = None,
        conditions: Sequence[str] | None = None,
        replicates: int | None = None,
        vary: Sequence[str] | None = None,
        max_attempts: int | None = None,
        max_cost_nanodollars: int | None = None,
    ) -> Study:
        """Create or open a private study without changing its retained identity.

        `max_attempts` fixes, at creation, how many attempts each cell may
        have. Reopening with another value is refused.
        """
        if max_cost_nanodollars is not None and (
            type(max_cost_nanodollars) is not int
            or not 0 <= max_cost_nanodollars <= MAX_SAFE_INTEGER
        ):
            raise ValueError("Use a nonnegative integer for max_cost_nanodollars.")
        requested = plan_for(conditions, replicates)
        if isinstance(vary, str):
            raise ValueError("Supply a sequence of field names for vary.")
        root = Path(directory)
        if root.is_symlink():
            raise ValueError("Study directory cannot be a link")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        metadata = root / "study.json"
        if (root / "run.json").exists():
            raise RunCheckFailed("This is a run. Select a study folder.")
        if metadata.exists() or metadata.is_symlink():
            info = cls.read(root).info
            if description is not None and info.description != description:
                raise ValueError(
                    "Study description differs from the saved study settings"
                )
            if max_attempts is not None and info.max_attempts != max_attempts:
                raise ValueError("max_attempts differs from the saved study settings")
        else:
            if any(
                (root / name).exists()
                for name in ("attempts.jsonl", "runs", "runs.csv")
            ):
                raise RunCheckFailed(
                    "Study records exist but study.json is missing. Restore the original file."
                )
            info = StudyInfo(
                id=local_name(root.name),
                plan=requested,
                vary=tuple(vary or ()),
                description=description or "",
                created_at=utc_now(),
                mase_version=installed_platform().version,
                max_cost_nanodollars=max_cost_nanodollars,
                max_attempts=DEFAULT_MAX_ATTEMPTS
                if max_attempts is None
                else max_attempts,
            )
            write_private(metadata, metadata_bytes(info))
            return cls(root, info)
        study = cls(root, info)
        if vary is not None and tuple(vary) != info.vary:
            raise StudyRefused("Replicate fields must match the original study.")
        if max_cost_nanodollars is None and not requested:
            return study
        with study._session(exclusive=True) as current:
            study._require_current()
            updated = current.extend(requested)
            if max_cost_nanodollars is not None:
                updated = updated.model_copy(
                    update={"max_cost_nanodollars": max_cost_nanodollars}
                )
            if updated != current:
                log = read_log(root)
                _check_names(log.claims, [name for name, _ in requested])
                study._history(log)
                replace_private(metadata, metadata_bytes(updated))
            return cls(root, updated)

    def attempts(self) -> tuple[AttemptClaim, ...]:
        """Return the checked attempt claims of the study, in claim order."""
        self._require_current()
        return read_log(self.directory).claims

    def _require_current(self) -> None:
        if self.info.schema_version != STUDY_FORMAT:
            raise ValueError(
                f"Study {self.info.id} uses study format "
                f"{self.info.schema_version}. Use load_study to read it. "
                "Start a new study to add runs."
            )

    @contextmanager
    def _locked(
        self, name: str = ".study.lock", *, exclusive: bool = True
    ) -> Generator[int]:
        """Hold the exclusive study lock while the attempt log changes."""
        descriptor = os.open(
            self.directory / name,
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
        )
        try:
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                raise ValueError("Study lock must be one private regular file")
            mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
            _lock(descriptor, mode if name == ".study.lock" else mode | fcntl.LOCK_NB)
            yield descriptor
        finally:
            os.close(descriptor)

    def _claim(
        self,
        condition: str,
        replicate: str | None,
        manifest: RunManifest,
        *,
        checked: StudyLog | None = None,
        owner: ExitStack | None = None,
    ) -> AttemptClaim:
        """Claim the next attempt of a cell under the study rules."""
        execution = manifest.run.execution_id
        design = design_digest(manifest)
        runtime = runtime_digest(manifest)
        with self._locked():
            log = checked or read_log(self.directory)
            claims = log.claims
            if checked is None:
                check_run_folders(self.directory, claims)
            if claims and runtime != claims[0].runtime_digest:
                raise StudyRefused(
                    "The study's runtime differs from this run. Restore the original build and settings or start a new study."
                )
            if checked is None:
                _check_names(claims, (condition,))
                if any(
                    name != condition and name.casefold() == condition.casefold()
                    for name, _ in Study.read(self.directory).info.plan
                ):
                    raise StudyRefused("Use the condition name from the study plan.")
            # A parallel plan has already indexed all existing assignments.
            cells = (
                []
                if checked is not None
                else [item for item in claims if item.condition == condition]
            )
            if replicate is not None and any(
                item.replicate != replicate
                and item.replicate.casefold() == replicate.casefold()
                for item in cells
            ):
                raise StudyRefused(
                    "Replicate names must differ even when case is ignored."
                )
            replaces = None
            if replicate is None:
                used = {item.replicate for item in cells}
                parent = self.directory / "runs" / condition
                number = 1
                while f"r{number:02d}" in used or (parent / f"r{number:02d}").exists():
                    number += 1
                replicate, attempt = f"r{number:02d}", 1
            else:
                replicate = local_name(replicate)
                earlier = [item for item in cells if item.replicate == replicate]
                attempt = len(earlier) + 1
                if earlier:
                    replaces = self._replacement(earlier, design, log)
            signature = (
                log.designs[condition]
                if checked is not None
                else _check_design(log, manifest, condition, replicate, self.info.vary)
            )
            claim = AttemptClaim(
                condition=condition,
                replicate=replicate,
                attempt=attempt,
                execution_id=execution,
                seed=manifest.run.seed,
                design_digest=design,
                condition_digest=signature,
                runtime_digest=runtime,
                path=attempt_path(condition, replicate, attempt),
                claimed_at=utc_now(),
                tracks_start=True,
                replaces=replaces,
            )
            parent = (self.directory / claim.path).parent
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            # Cover the gap between assignment and the run's own lease.
            # Parallel sessions already hold the exclusive study lock.
            if owner is not None and self.info.max_attempts > 1:
                fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                owner.callback(os.close, fd)
                _lock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            append_attempt(self.directory, claim, log.end)
            if checked is None:
                self._write_summary(
                    (*claims, claim), log.scorer, log.unstarted | {execution}, execution
                )
            return claim

    def _replacement(
        self,
        earlier: list[AttemptClaim],
        design: str,
        log: StudyLog,
    ) -> ReplacedAttempt:
        """Check that a cell may have another attempt and name the one it replaces."""
        first, last = earlier[0], earlier[-1]
        # A declared seed is part of the design. A seed that MASE derives
        # from the execution ID belongs to the execution, like the ID.
        if design != first.design_digest:
            raise StudyRefused(
                "A new attempt must have the design of the cell's first attempt: "
                "the same spec, project sources, settings and MASE build"
            )
        if len(earlier) >= self.info.max_attempts:
            raise StudyRefused(
                f"The cell has used its {self.info.max_attempts} attempts"
            )
        outcomes = [
            attempt_outcome(
                self.directory / item.path,
                log.scorer,
                unstarted=item.execution_id in log.unstarted,
            )
            for item in earlier
        ]
        if any(item.accepted for item in outcomes):
            raise StudyRefused("The cell already has an accepted attempt")
        outcome = outcomes[-1]
        if (
            last.tracks_start
            and last.execution_id not in log.unstarted
            and not RunLayout(self.directory / last.path).inputs.is_file()
        ):
            raise StudyRefused("Restore the missing run before replacing this attempt.")
        if outcome.unscored:
            raise StudyRefused(
                "The last attempt of the cell completed, but the selected scorer "
                "has no report for it. Score the study with study.score; do not "
                "run the cell again"
            )
        if not outcome.replaceable:
            raise StudyRefused("The last attempt of the cell can resume; resume it")
        # An attempt without a status can belong to a live process: one that
        # has not reached its first checkpoint, or one that exports its
        # evidence. The runner lease tells it from a stopped process.
        if outcome.status == "pending" and runner_active(
            RunLayout(self.directory / last.path).state
        ):
            raise StudyRefused(
                "A process still runs the last attempt of the cell; wait for it"
            )
        return ReplacedAttempt(
            execution_id=last.execution_id,
            status=outcome.status,
            stop_reason=outcome.stop_reason,
            validity=None if outcome.validity is None else outcome.validity.value,
        )

    def _write_summary(
        self,
        claims: tuple[AttemptClaim, ...],
        scorer: ScorerIdentity | None,
        unstarted: frozenset[ExecutionId],
        changed: ExecutionId | None = None,
        cached: dict[ExecutionId, AttemptOutcome] | None = None,
    ) -> int:
        """Recompute all attempts of the changed replicate from the evidence."""
        earlier = self._summary_rows() if changed is not None else {}
        if earlier:
            # Copy unrelated rows for display only. Never select from the CSV.
            changed_key = next(
                (c.condition, c.replicate) for c in claims if c.execution_id == changed
            )
            for c in claims:
                if (c.condition, c.replicate) == changed_key:
                    earlier.pop(str(c.execution_id), None)
        selected: set[tuple[str, str]] = set()
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream, fieldnames=STUDY_INDEX_COLUMNS)
        writer.writeheader()
        for claim in claims:
            key = str(claim.execution_id)
            row = earlier.get(key)
            if row is None:
                folder = self.directory / claim.path
                outcome = cached.get(claim.execution_id) if cached else None
                if outcome is None:
                    outcome = attempt_outcome(
                        folder, scorer, unstarted=claim.execution_id in unstarted
                    )
                row = study_row(folder, claim, outcome, selected).csv_row()
            writer.writerow(row)
        replace_private(self.directory / "runs.csv", stream.getvalue().encode())
        return len(claims)

    def _summary_rows(self) -> dict[str, dict[str, str]]:
        """Return the rows of the current summary by execution ID, or none."""
        path = self.directory / "runs.csv"
        if not path.is_file():
            return {}
        reader = csv.DictReader(
            io.StringIO(read_private(path, limit=MAX_SUMMARY_BYTES).decode())
        )
        if reader.fieldnames != list(STUDY_INDEX_COLUMNS):
            return {}
        return {row["execution_id"]: row for row in reader}

    def refresh(self, execution_id: ExecutionId | None = None) -> int:
        """Rebuild the `runs.csv` summary from the claims and the run outcomes.

        The summary is for people; `load_study` reads the claims and the runs.
        With an execution ID, refresh its whole replicate. Return the number
        of summary rows. A format 1 study keeps its index unchanged.
        """
        if self.info.schema_version != STUDY_FORMAT:
            return 0
        return self._refresh(execution_id)

    def _refresh(
        self,
        execution_id: ExecutionId | None = None,
        cached: dict[ExecutionId, AttemptOutcome] | None = None,
    ) -> int:
        with self._locked():
            log = read_log(self.directory)
            if execution_id is not None and execution_id not in {
                item.execution_id for item in log.claims
            }:
                raise ValueError("Study run assignment is unavailable")
            return self._write_summary(
                log.claims, log.scorer, log.unstarted, execution_id, cached
            )

    def scorer(self) -> ScorerIdentity | None:
        """Return the scorer that decides acceptance, or None for each run's own."""
        self._require_current()
        return read_log(self.directory).scorer

    def score(self, scorer: ScorerCallback, identity: ScorerIdentity) -> int:
        """Score every completed attempt with one scorer version, and use it.

        Each attempt whose execution completed with verified world evidence
        is scored from its verified evidence with `score_run`; a report that
        exists for this version is kept. The attempt log then records the
        scorer, and from that event on its reports decide which attempts are
        accepted and which may be replaced, for every attempt of the study.
        Score again after new attempts. Return the number of scored attempts.
        """
        self._require_current()
        with self._session(exclusive=True):
            return self._score(scorer, identity)

    def _score(self, scorer: ScorerCallback, identity: ScorerIdentity) -> int:
        scored = 0
        for claim in read_log(self.directory).claims:
            directory = self.directory / claim.path
            outcome = attempt_outcome(directory)
            status = outcome.run_status
            if (
                outcome.status == "completed"
                and status is not None
                and status.world_evidence == "verified"
            ):
                score_run(directory, scorer, identity)
                scored += 1
        with self._locked():
            if read_log(self.directory).scorer != identity:
                append_scored(
                    self.directory,
                    StudyScored(
                        scorer_id=identity.scorer_id,
                        version=identity.version,
                        scored_at=utc_now(),
                    ),
                )
        self.refresh()
        return scored

    @contextmanager
    def _session(self, *, exclusive: bool = False) -> Generator[StudyInfo]:
        """A study with a spending limit has one scheduler across processes."""
        with self._locked(".scheduler.lock", exclusive=exclusive) as fd:
            current = Study.read(self.directory).info
            missing_limit = "max_cost_nanodollars" not in current.model_fields_set
            if (
                missing_limit or current.max_cost_nanodollars is not None
            ) and not exclusive:
                _lock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                current = Study.read(self.directory).info
            if "max_cost_nanodollars" not in current.model_fields_set:
                report = self.directory / "parallel.json"
                if report.is_file():
                    saved = parse_json(read_private(report, limit=16384))
                    if (
                        not isinstance(saved, dict)
                        or "max_cost_nanodollars" not in saved
                    ):
                        raise StudyRefused("Cannot determine the study spending limit.")
                    current = StudyInfo.model_validate(
                        {
                            **current.model_dump(),
                            "max_cost_nanodollars": saved["max_cost_nanodollars"],
                        }
                    )
                    replace_private(
                        self.directory / "study.json", metadata_bytes(current)
                    )
            yield current

    def _history(
        self, log: StudyLog, cached: dict[ExecutionId, AttemptOutcome] | None = None
    ) -> tuple[int, _History]:
        """Read assignment, outcome and spending once per previous attempt."""
        check_run_folders(self.directory, log.claims)
        chosen: _History = {}
        spent = 0
        for claim in log.claims:
            folder = self.directory / claim.path
            layout = RunLayout(folder)
            pending = claim.execution_id in log.unstarted
            if not claim.tracks_start and not folder.exists():
                # A setup marker identifies an assignment without a start event.
                marker = folder.with_name(f".{folder.name}.pending")
                pending = (
                    marker.is_file()
                    and read_private(marker, limit=64)
                    == str(claim.execution_id).encode()
                )
            if not pending or folder.exists():
                check_assignment(folder, self.info.id, claim, self.info.vary)
            outcome = None
            if pending and layout.database.exists() and not layout.status.exists():
                with Store(layout.database) as store, store.transaction() as connection:
                    if connection.execute(
                        "SELECT 1 FROM metadata UNION ALL SELECT 1 FROM provider_dispatches LIMIT 1"
                    ).fetchone():
                        raise StudyRefused(
                            "An unstarted attempt contains execution data."
                        )
            if not pending or layout.status.exists():
                outcome = attempt_outcome(folder, log.scorer)
                spent += _previous_cost(folder, outcome)
                if cached is not None and outcome.status in {"completed", "failed"}:
                    cached[claim.execution_id] = outcome
            key = claim.condition, claim.replicate
            # Keep the first accepted result, otherwise the most recent attempt.
            prior = chosen.get(key)
            if not prior or not prior[1] or not prior[1].accepted:
                chosen[key] = claim, outcome
        return spent, chosen

    @contextmanager
    def execution(self) -> Generator[StudyRequests]:
        """Apply the current study limit to a single run or resume."""
        with self._session() as info:
            self._require_current()
            limit = info.max_cost_nanodollars
            spent = (
                self._history(read_log(self.directory))[0] if limit is not None else 0
            )
            yield StudyRequests(limit, spent, 1)

    def _started(self, execution: ExecutionId, log: StudyLog | None = None) -> None:
        with self._locked():
            append_start(
                self.directory, execution, (log or read_log(self.directory)).end
            )

    def _assigned(
        self, prepared: PreparedRun, claim: AttemptClaim, log: StudyLog | None = None
    ) -> PreparedRun:
        """Add the assigned identity without reconstructing the experiment."""
        request = _placed(prepared.request, self, claim.condition, claim)
        if claim.tracks_start:
            request = replace(
                request, on_start=partial(self._started, claim.execution_id, log)
            )
        identity = prepared.manifest.run.model_copy(
            update={"replicate": claim.replicate, "attempt": claim.attempt}
        )
        return replace(
            prepared,
            request=request,
            manifest=prepared.manifest.model_copy(update={"run": identity}),
        )

    def _reusable(
        self, chosen: _History, targets: dict[str, int]
    ) -> dict[_Cell, RunResult]:
        """Keep all finished results even if the budget stops new jobs."""
        results: dict[_Cell, RunResult] = {}
        for key, (claim, outcome) in chosen.items():
            condition, replicate = key
            if not in_plan(replicate.lower(), targets.get(condition, 0)):
                continue
            if replicate.startswith("R"):
                raise StudyRefused(
                    "Replicate names must differ even when case is ignored."
                )
            if (
                outcome
                and outcome.run_status
                and (outcome.status == "completed" or outcome.replaceable)
            ):
                results[key] = RunResult(
                    self.directory / claim.path, outcome.run_status, *key
                )
        return results

    async def run_many(
        self,
        experiment: Callable[[ExecutionId, str, str], RunRequest],
        *,
        conditions: Sequence[str] | None = None,
        replicates: int | None = None,
        max_concurrent_runs: int,
        transport: ModelTransport | None = None,
        transports: Mapping[str, ModelTransport] | None = None,
        allow_network: bool = False,
    ) -> list[RunResult]:
        """Schedule one run per condition and replicate and reuse completed work."""
        self._require_current()
        requested = plan_for(conditions, replicates)
        if type(max_concurrent_runs) is not int or max_concurrent_runs < 1:
            raise ValueError("max_concurrent_runs must be a positive integer.")
        with self._session(exclusive=True) as info, ExitStack() as pacing:
            targets = dict(requested or info.plan)
            if not targets:
                raise ValueError(
                    "Define conditions and replicates when opening the study."
                )
            names = tuple(targets)
            preparation = pacing.enter_context(ThreadPoolExecutor(max_workers=1))
            # A new study binds its transport before yielding to other callers.
            reader = preparation if (self.directory / ATTEMPTS_FILE).exists() else None
            log = await finish_work(reader, lambda: read_log(self.directory))
            _check_names(log.claims, names)
            updated = info.extend(requested)
            cached: dict[ExecutionId, AttemptOutcome] = {}
            spent, chosen = await finish_work(
                reader, lambda: self._history(log, cached)
            )
            if updated != info:
                replace_private(self.directory / "study.json", metadata_bytes(updated))
            batch = StudyRequests(info.max_cost_nanodollars, spent, max_concurrent_runs)
            results = self._reusable(chosen, targets)

            def prepare(
                execution: ExecutionId, condition: str, replicate: str
            ) -> PreparedRun:
                request = experiment(execution, condition, replicate)
                if request.spec.execution_id != execution:
                    raise ValueError(
                        "The experiment must use the assigned execution ID."
                    )
                clients = transport_map(
                    request, transport, transports, allow_network, study=True
                )
                request = replace(
                    _placed(request, self, condition),
                    study_requests=batch,
                    replicate=replicate,
                )
                return prepare_execution(request, clients)

            pending = _jobs(targets, chosen, results, prepare, log, info.vary)
            first = next(pending, None)
            if first is None:
                return _ordered(results, names)
            # Reserve the transport before another caller can use different limits.
            controllers = first[0].pace(pacing)
            context = copy_context()
            ready = [first]
            if max_concurrent_runs > 1:
                await finish_work(
                    preparation,
                    lambda: context.run(
                        ready.extend, islice(pending, max_concurrent_runs - 1)
                    ),
                )
                for prepared, _, _ in ready[1:]:
                    prepared.pace(pacing, controllers)

            errors: list[Exception] = []
            cancelled = False

            async def worker(job: _Job | None) -> None:
                nonlocal cancelled
                try:
                    while job and not (batch.stopped or errors or cancelled):
                        prepared, previous, resume = job
                        request = prepared.request
                        condition, replicate = request.condition, request.replicate
                        assert condition is not None and replicate is not None
                        claim = previous or self._claim(
                            condition, replicate, prepared.manifest, checked=log
                        )
                        results[condition, replicate] = await execute_prepared(
                            self._assigned(prepared, claim, log),
                            self.directory / claim.path,
                            controllers,
                            export_executor=executor,
                            resume=resume,
                        )
                        if batch.stopped or errors or cancelled:
                            return
                        job = await finish_work(
                            preparation, lambda: context.run(next, pending, None)
                        )
                        if job:
                            job[0].pace(pacing, controllers)
                except asyncio.CancelledError:
                    cancelled = True
                    raise
                except Exception as error:
                    # Let active runs settle requests before reporting failures.
                    errors.append(error)

            try:
                with ThreadPoolExecutor(max_workers=1) as executor:
                    async with asyncio.TaskGroup() as group:
                        for job in ready:
                            group.create_task(worker(job))
                        ready.clear()
            finally:

                def report() -> None:
                    try:
                        self._refresh(cached=cached)
                    except Exception as error:
                        errors.append(error)
                    replace_private(
                        self.directory / "parallel.json",
                        canonical_bytes(
                            batch.report(sum(targets.values()), len(results))
                        ),
                    )

                try:
                    await finish_work(preparation, report)
                except Exception as error:
                    errors.append(error)
            if errors:
                raise ExceptionGroup("Study stopped after active runs finished", errors)
            if cancelled:
                raise asyncio.CancelledError
            return _ordered(results, names)

    async def run(
        self,
        factory: Callable[[ExecutionId], RunRequest],
        *,
        condition: str,
        replicate: str | None = None,
        transport: ModelTransport | None = None,
        transports: Mapping[str, ModelTransport] | None = None,
        transport_factories: Mapping[str, TransportFactory] | None = None,
        allow_network: bool = False,
        pause_after_round: int | None = None,
    ) -> RunResult:
        """Build a fresh request and run it as the next attempt of a cell.

        Without `replicate`, the run starts a new cell. With `replicate`, it
        makes the next attempt of that cell, which the study rules must allow.
        The factory uses the execution ID for policies and accounts.
        It also sets the seed for the experiment.
        """
        with self.execution() as batch:
            condition = local_name(condition)
            execution = ExecutionId(uuid4())
            request = factory(execution)
            if request.spec.execution_id != execution:
                raise ValueError("Request factory must use the assigned execution ID")
            async with open_transports(
                request, transport, transports, transport_factories, allow_network
            ) as clients:
                prepared = prepare_execution(
                    replace(_placed(request, self, condition), study_requests=batch),
                    clients,
                )
                if pause_after_round is not None and (
                    not request.resumable
                    or type(pause_after_round) is not int
                    or not 0 <= pause_after_round < request.spec.rounds
                ):
                    raise ValueError("Select a round inside a resumable run.")
                with ExitStack() as pacing:
                    controllers = prepared.pace(pacing)
                    claim = self._claim(
                        condition, replicate, prepared.manifest, owner=pacing
                    )
                    try:
                        return await execute_prepared(
                            self._assigned(prepared, claim),
                            self.directory / claim.path,
                            controllers,
                            pause_after_round=pause_after_round,
                        )
                    finally:
                        await asyncio.to_thread(self.refresh, execution)

    async def resume(
        self,
        factory: Callable[[ExecutionId], RunRequest],
        *,
        execution_id: ExecutionId,
        transport: ModelTransport | None = None,
        transports: Mapping[str, ModelTransport] | None = None,
        transport_factories: Mapping[str, TransportFactory] | None = None,
        allow_network: bool = False,
        pause_after_round: int | None = None,
        unknown_on_resume: Literal["block", "skip"] = "block",
    ) -> RunResult:
        """Resume a claimed attempt and rebuild the study summary."""
        with self.execution() as batch:
            claims = [
                item for item in self.attempts() if item.execution_id == execution_id
            ]
            if len(claims) != 1:
                raise ValueError("Study run assignment is unavailable")
            claim = claims[0]
            request = factory(execution_id)
            if request.spec.execution_id != execution_id:
                raise ValueError("Request factory must use the assigned execution ID")
            if request.spec.effective_seed != claim.seed:
                raise ValueError(
                    "Request seed differs from the retained study assignment"
                )
            request = replace(
                _placed(request, self, claim.condition, claim), study_requests=batch
            )
            try:
                return await resume_application_async(
                    request,
                    self.directory / claim.path,
                    transport=transport,
                    transports=transports,
                    transport_factories=transport_factories,
                    allow_network=allow_network,
                    pause_after_round=pause_after_round,
                    unknown_on_resume=unknown_on_resume,
                )
            finally:
                await asyncio.to_thread(self.refresh, execution_id)


def _placed(
    request: RunRequest,
    study: Study,
    condition: str,
    claim: AttemptClaim | None = None,
) -> RunRequest:
    """Return the request with its study placement.

    Without a claim, the placement is left out: the design digest does not
    include it.
    """
    return replace(
        request,
        study=study.info.id,
        condition=condition,
        replicate=None if claim is None else claim.replicate,
        attempt=None if claim is None else claim.attempt,
        shared_sources=True,
    )


def _jobs(
    targets: dict[str, int],
    chosen: _History,
    results: dict[_Cell, RunResult],
    prepare: Callable[[ExecutionId, str, str], PreparedRun],
    log: StudyLog,
    vary: tuple[str, ...],
) -> Iterator[_Job]:
    """Prepare new or interrupted runs in replicate order on a single thread."""
    runtime = log.claims[0].runtime_digest if log.claims else None
    for index in range(1, max(targets.values()) + 1):
        replicate = f"r{index:02d}"
        for condition, count in targets.items():
            key = condition, replicate
            if index > count or key in results:
                continue
            previous, outcome = chosen.get(key, (None, None))
            if previous and outcome and not outcome.resumable:
                raise StudyRefused(
                    f"Check the interrupted run at {previous.path} before continuing."
                )
            execution = previous.execution_id if previous else ExecutionId(uuid4())
            prepared = prepare(execution, *key)
            manifest = prepared.manifest
            current = runtime_digest(manifest)
            if runtime is not None and current != runtime:
                raise StudyRefused(
                    "All runs in a study must use the same build and RunSettings."
                )
            runtime = current
            _check_design(log, manifest, condition, replicate, vary)
            if previous and previous.design_digest != design_digest(manifest):
                raise StudyRefused(f"The design changed for {condition}/{replicate}.")
            yield prepared, previous, outcome is not None


def _ordered(
    results: dict[_Cell, RunResult],
    conditions: Sequence[str],
) -> list[RunResult]:
    order = {name: i for i, name in enumerate(conditions)}
    keys = sorted(results, key=lambda key: (order[key[0]], int(key[1][1:])))
    return [results[key] for key in keys]


def _previous_cost(directory: Path, outcome: AttemptOutcome) -> int:
    """Count prior attempts, including unresolved requests after a hard stop."""
    layout = RunLayout(directory)
    status = outcome.run_status
    if status is not None and status.execution in {"completed", "failed"}:
        return status.cost_nanodollars
    if not layout.database.is_file():
        raise StudyRefused(f"Cannot determine prior spending for {directory.name}.")
    # After an interruption the journal can be newer than the last status.
    # A reservation that was never dispatched did not reach the provider.
    with Store(layout.database) as store:
        return sum(
            usage_contribution(r)[3]
            for r in ProviderJournal(store).records()
            if r.state != DispatchState.RESERVED
        )


def _lock(fd: int, mode: int) -> None:
    try:
        fcntl.flock(fd, mode)
    except BlockingIOError as exc:
        raise StudyRefused("Another process or task is running this study.") from exc


def _check_names(claims: tuple[AttemptClaim, ...], names: Sequence[str]) -> None:
    existing = {c.condition.casefold(): c.condition for c in claims}
    if any(existing.get(n.casefold(), n) != n for n in names):
        raise StudyRefused("Condition names must differ even when case is ignored.")


def _check_design(
    log: StudyLog,
    manifest: RunManifest,
    condition: str,
    replicate: str,
    vary: tuple[str, ...],
) -> str:
    signature = condition_digest(manifest, replicate, vary)
    if log.designs.setdefault(condition, signature) != signature:
        raise StudyRefused(
            f"The design changed for {condition}/{replicate}. Start a new condition or study."
        )
    return signature
