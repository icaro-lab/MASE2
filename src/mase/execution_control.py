"""Read the status of a run or prevent further actions."""

import sqlite3
from dataclasses import dataclass
from typing import BinaryIO

from mase import decisions
from mase.encoding import JsonValue, canonical_bytes, digest
from mase.engine_state import SqliteState
from mase.evidence_types import WORLD_FORMAT, WORLD_FORMAT_VERSION, event_line
from mase.lifecycle import transition, validate_stop_reason
from mase.provider import stop_dispatches
from mase.schemas import ExecutionStatus
from mase.state_serialization import (
    read_metadata,
    read_specification,
    stored_json,
    stored_object,
    write_metadata,
)
from mase.storage import Store, StoreUnavailable, append_event
from mase.world.state import summary


@dataclass(frozen=True, slots=True)
class ExecutionSummary:
    execution_id: str
    status: str
    logical_round: int
    contains_evidence: bool = False
    # The runner state of a resumable run: running, paused, suspended, or
    # blocked. None when the run keeps no runner checkpoint.
    runner: str | None = None


def _status(connection: sqlite3.Connection) -> ExecutionStatus:
    value = read_metadata(connection, "status")
    if not isinstance(value, str):
        raise StoreUnavailable("Stored execution status is invalid.")
    return ExecutionStatus(value)


def _logical_round(connection: sqlite3.Connection) -> int:
    value = read_metadata(connection, "round")
    if type(value) is not int or value < 0:
        raise StoreUnavailable("Stored logical round is invalid.")
    return value


def read_status(store: Store) -> ExecutionSummary:
    """Return validated execution metadata without participant evidence."""
    with store.transaction() as connection:
        spec = read_specification(connection)
        status = _status(connection)
        logical_round = _logical_round(connection)
        if logical_round >= spec.rounds:
            raise StoreUnavailable("Stored logical round exceeds the execution limit.")
        checkpoint = read_metadata(connection, "runner_checkpoint", required=False)
        runner = checkpoint.get("reason") if isinstance(checkpoint, dict) else None
        return ExecutionSummary(
            str(spec.execution_id),
            status.value,
            logical_round,
            runner=runner if isinstance(runner, str) else None,
        )


def stop_execution(store: Store, reason: str) -> None:
    """Save the stop request before closing the run."""
    reason = validate_stop_reason(reason)
    with store.transaction() as connection:
        status = _status(connection)
        if status is ExecutionStatus.FROZEN:
            return
        if status is not ExecutionStatus.DRAINING:
            transition(status, ExecutionStatus.DRAINING)
            connection.execute(
                "UPDATE metadata SET value=? WHERE key='status'",
                (canonical_bytes(ExecutionStatus.DRAINING.value),),
            )
            append_event(
                connection,
                "execution.status",
                {"status": ExecutionStatus.DRAINING.value},
            )
            append_event(connection, "execution.stopped", {"reason": reason})
    try:
        with store.transaction() as connection:
            if _status(connection) is ExecutionStatus.FROZEN:
                return
            stop_record = connection.execute(
                "SELECT payload FROM events WHERE kind='execution.stopped' ORDER BY sequence LIMIT 1"
            ).fetchone()
            if stop_record is None:
                raise StoreUnavailable("Stop cutoff evidence is absent.")
            original_reason = validate_stop_reason(
                stored_object(stored_json(stop_record[0])).get("reason")
            )
            decisions.interrupt_pending(
                connection, _logical_round(connection), original_reason
            )
            if connection.execute(
                "SELECT 1 FROM provider_dispatches WHERE state IN "
                "('counting','counted','reserved','dispatched') LIMIT 1"
            ).fetchone():
                stop_dispatches(connection)
    except Exception as exc:
        raise StoreUnavailable(
            "Admission is closed; execution cleanup failed. Retry stop after repair."
        ) from exc


def accounting_frontier(connection: sqlite3.Connection) -> dict[str, JsonValue] | None:
    """Return the accounting prefix that the frozen world must retain."""
    row = connection.execute(
        "SELECT sequence,event_hash FROM accounting_events "
        "ORDER BY sequence DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    return {"accounting_sequence": int(row[0]), "accounting_hash": str(row[1])}


def _final_hash(connection: sqlite3.Connection) -> tuple[int, str]:
    row = connection.execute(
        "SELECT sequence,event_hash FROM events ORDER BY sequence DESC LIMIT 1"
    ).fetchone()
    if row is None:
        raise StoreUnavailable("World log is empty.")
    return int(row[0]), str(row[1])


def freeze_execution(store: Store) -> str:
    """Freeze retained state and return the world digest of the final event."""
    with store.transaction() as connection:
        current = _status(connection)
        if current == ExecutionStatus.FROZEN:
            return _final_hash(connection)[1]
        transition(current, ExecutionStatus.FROZEN)
        write_metadata(connection, "status", ExecutionStatus.FROZEN.value)
        append_event(
            connection, "execution.status", {"status": ExecutionStatus.FROZEN.value}
        )
        state: dict[str, JsonValue] = summary(SqliteState(connection))
        provider_frontier = accounting_frontier(connection)
        if provider_frontier is not None:
            append_event(connection, "provider.frontier", provider_frontier)
        append_event(connection, "execution.frozen", {"state_digest": digest(state)})
        return _final_hash(connection)[1]


def write_world(store: Store, destination: BinaryIO) -> str:
    """Stream a frozen world log as JSON Lines and return its world digest."""
    with store.transaction() as connection:
        if _status(connection) != ExecutionStatus.FROZEN:
            raise StoreUnavailable("World export requires a frozen execution.")
        spec = read_specification(connection)
        frontier, world_digest = _final_hash(connection)
        destination.write(
            canonical_bytes(
                {
                    "execution_id": str(spec.execution_id),
                    "format": WORLD_FORMAT,
                    "frontier": frontier,
                    "version": WORLD_FORMAT_VERSION,
                }
            )
            + b"\n"
        )
        for row in connection.execute("SELECT * FROM events ORDER BY sequence"):
            destination.write(event_line(dict(row)))
        return world_digest
