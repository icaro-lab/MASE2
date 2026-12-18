"""Lock the run folder and save checkpoints."""

import os
import sqlite3
import stat
from pathlib import Path
from types import TracebackType
from typing import Self

from mase.checkpoint_types import PolicyCheckpoint, ResumeUnavailable, RunnerCheckpoint
from mase.encoding import canonical_bytes, load_stored
from mase.state_serialization import read_metadata, write_metadata
from mase.storage import Store, StoreUnavailable, append_event


def save_policy(
    connection: sqlite3.Connection, participant: str, value: PolicyCheckpoint
) -> None:
    value = PolicyCheckpoint.model_validate(value)
    payload = value.model_dump(mode="json")
    if (
        read_metadata(connection, "policy_checkpoint:" + participant, required=False)
        != payload
    ):
        append_event(
            connection,
            "policy.checkpoint",
            {"participant_id": participant, "checkpoint": payload},
        )
    write_metadata(connection, "policy_checkpoint:" + participant, payload)


def read_checkpoint(store: Store) -> RunnerCheckpoint:
    with store.transaction() as connection:
        raw = read_metadata(connection, "runner_checkpoint", required=False)
        if raw is None:
            raise ResumeUnavailable("Execution has no resumable checkpoint")
        event = connection.execute(
            "SELECT payload FROM events WHERE kind='execution.checkpoint' ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        if event is None or load_stored(event[0]) != raw:
            raise ResumeUnavailable("Checkpoint differs from its retained event")
        return RunnerCheckpoint.model_validate_json(canonical_bytes(raw))


def save_checkpoint(
    connection: sqlite3.Connection, checkpoint: RunnerCheckpoint
) -> None:
    """Save one checkpoint in the caller's world transaction."""
    payload = checkpoint.model_dump(mode="json")
    append_event(connection, "execution.checkpoint", payload)
    write_metadata(connection, "runner_checkpoint", payload)


def state_can_resume(database: Path) -> bool:
    """Return whether a working database holds an execution that can resume.

    A resume continues a running execution from its checkpoint. A run that
    stopped before its first round has no running execution, and a run that
    stopped during its export has an execution that ended.
    """
    try:
        with Store(database) as store, store.transaction() as connection:
            return (
                read_metadata(connection, "status", required=False) == "running"
                and read_metadata(connection, "runner_checkpoint", required=False)
                is not None
            )
    except StoreUnavailable:
        return False


def runner_active(directory: Path) -> bool:
    """Return whether a process holds the lock on the working folder."""
    try:
        import fcntl
    except ImportError:
        return False
    try:
        descriptor = os.open(
            directory / "runner.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        )
    except FileNotFoundError:
        return False
    try:
        # A shared lock conflicts only with the exclusive lock of a runner.
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(descriptor)
    return False


class RunnerLease:
    """Exclude concurrent runners and bind each owner to a durable writer epoch."""

    def __init__(self, directory: Path) -> None:
        self._path = directory / "runner.lock"
        self._descriptor: int | None = None

    def __enter__(self) -> Self:
        try:
            import fcntl
        except ImportError as error:
            raise ResumeUnavailable(
                "Runner ownership requires POSIX file locks"
            ) from error
        descriptor = os.open(
            self._path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
        )
        acquired = False
        try:
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_nlink != 1
            ):
                raise ResumeUnavailable("Runner lock must be one private regular file")
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ResumeUnavailable(
                    "Another process owns this execution"
                ) from error
            self._descriptor = descriptor
            acquired = True
            return self
        finally:
            if not acquired:
                os.close(descriptor)

    def claim(self, store: Store) -> int:
        if self._descriptor is None:
            raise ResumeUnavailable("Runner ownership requires an acquired lease")
        with store.transaction() as connection:
            previous = read_metadata(connection, "runner_epoch", required=False)
            if previous is not None and type(previous) is not int:
                raise ResumeUnavailable("Runner epoch is invalid")
            epoch = (previous if isinstance(previous, int) else 0) + 1
            write_metadata(connection, "runner_epoch", epoch)
        store.bind_writer_epoch(epoch)
        return epoch

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._descriptor is not None:
            os.close(self._descriptor)
            self._descriptor = None
