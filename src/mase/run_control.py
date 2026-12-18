"""Control retained runs without loading project callbacks or sending requests."""

import stat
from pathlib import Path

from mase.checkpoint_types import ResumeUnavailable, RunnerCheckpoint
from mase.checkpoints import RunnerLease, read_checkpoint
from mase.evidence import verify_world
from mase.execution_control import (
    ExecutionSummary,
    freeze_execution,
    read_status,
    stop_execution,
    write_world,
)
from mase.provider import ProviderJournal
from mase.provider_protocol import ProtocolError, response_usage
from mase.provider_schemas import DispatchRecord
from mase.provider_types import ProviderUsage
from mase.run_artifacts import write_export
from mase.run_layout import RunLayout, require_external_output
from mase.schemas import DispatchId
from mase.state_serialization import read_metadata, write_metadata
from mase.storage import Store
from mase.verify.accounting import verify_accounting


def _layout(directory: Path) -> RunLayout:
    layout = RunLayout(directory)
    for path in (directory, layout.state):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError("Run working directories must be private directories")
    info = layout.database.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Working database must be one regular file")
    return layout


def read_run_status(directory: Path) -> ExecutionSummary:
    with Store(_layout(directory).database) as store:
        return read_status(store)


def read_run_checkpoint(directory: Path) -> RunnerCheckpoint:
    with Store(_layout(directory).database) as store:
        return read_checkpoint(store)


def read_run_dispatch(directory: Path, dispatch_id: DispatchId) -> DispatchRecord:
    with Store(_layout(directory).database) as store:
        record = ProviderJournal(store).get(dispatch_id)
        if record is None:
            raise ValueError("Provider request is absent")
        return record


def pause_run(directory: Path) -> ExecutionSummary:
    """Request a pause after the current round and its completion check."""
    with Store(_layout(directory).database) as store:
        with store.transaction() as connection:
            if (
                read_metadata(connection, "runner_checkpoint", required=False) is None
                or read_metadata(connection, "status") != "running"
            ):
                raise ResumeUnavailable("Pause requires a running resumable execution")
            write_metadata(connection, "pause_requested", True)
        return read_status(store)


def stop_run(directory: Path, reason: str = "operator") -> ExecutionSummary:
    with Store(_layout(directory).database) as store:
        stop_execution(store, reason)
        return read_status(store)


def export_run_world(directory: Path, destination: Path) -> str:
    """Freeze a stopped world and verify the staged file before publication."""
    require_external_output(directory, destination)
    with Store(_layout(directory).database) as store:
        freeze_execution(store)
        write_export(
            destination, lambda stream: write_world(store, stream), check=verify_world
        )
    return verify_world(destination).world_digest


def export_run_accounting(
    directory: Path, destination: Path, world: Path | None = None
) -> str | None:
    require_external_output(directory, destination)
    retained = verify_world(world or RunLayout(directory).world)
    with Store(_layout(directory).database) as store:
        write_export(
            destination,
            ProviderJournal(store).export_accounting,
            check=lambda path: verify_accounting(retained, path),
        )
    return verify_accounting(retained, destination).digest


def reconcile_run_response(
    directory: Path,
    dispatch_id: DispatchId,
    response_body: bytes,
    usage: ProviderUsage | None = None,
    *,
    status_code: int = 200,
    request_id: str | None = None,
    usage_evidence: str | None = None,
) -> DispatchRecord:
    """Retain an obtained response or usage without sending a provider request.

    Supplied usage can fill unknown categories. Its evidence description is an
    operator assertion; verification checks consistency with known values.
    Existing exports and decisions retain their original content.
    """
    layout = _layout(directory)
    with RunnerLease(layout.state), Store(layout.database) as store:
        status = read_status(store).status
        if status != "frozen":
            checkpoint = read_checkpoint(store)
            if status != "running" or checkpoint.reason not in {
                "paused",
                "suspended",
                "blocked",
            }:
                raise ResumeUnavailable("Reconciliation requires an inactive runner")
        journal = ProviderJournal(store)
        record = journal.get(dispatch_id)
        if record is None:
            raise ValueError("Provider request is absent")
        if usage is None:
            try:
                usage = response_usage(
                    response_body, journal.account(record.participant_id).target
                )
            except ProtocolError:
                usage = None
        return journal.complete(
            dispatch_id,
            response_body,
            status_code=status_code,
            request_id=request_id,
            usage=usage,
            usage_evidence=usage_evidence,
            reconcile=True,
        )
