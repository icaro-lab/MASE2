"""Store execution evidence in a local SQLite database."""

import hashlib
import os
import shutil
import sqlite3
import stat
import threading
from collections.abc import Generator
from contextlib import contextmanager
from importlib.resources import files
from pathlib import Path
from types import TracebackType
from typing import Self, cast

from mase.capacity import (
    EFFECT_PART_BYTES,
    EFFECT_PART_KIND,
    FREE_DISK_MARGIN_PERCENT,
    MAX_EVENT_BYTES,
    MIN_EVIDENCE_BYTES,
    TERMINAL_EVENT_RESERVE_BYTES,
)
from mase.encoding import JsonValue, canonical_bytes, load_stored

SCHEMA_VERSION = 4
_TERMINAL_EVENT_KINDS = {
    "execution.status",
    "execution.stopped",
    "execution.frozen",
    "decision.interrupted",
    "provider.frontier",
}


class StoreUnavailable(RuntimeError):
    """Report a store fault that prevents a reliable operation."""


class EvidenceCapacityExhausted(StoreUnavailable):
    """Report that the run has no room for more evidence.

    The world log reached its capacity, or the file system has too little
    free space for the next round. The run can still stop and close.
    """


def _statements(script: str) -> Generator[str]:
    pending: list[str] = []
    for character in script:
        pending.append(character)
        if character == ";" and sqlite3.complete_statement("".join(pending)):
            yield "".join(pending)
            pending.clear()
    remainder = "".join(pending).strip()
    if remainder:
        yield remainder


def _normalized(statement: str) -> str:
    return " ".join(statement.rstrip().removesuffix(";").split())


def _object_name(statement: str) -> str:
    words = statement.split()
    return words[3] if words[1] == "UNIQUE" else words[2]


# Each deferred foreign key leads a full index on its child column. A
# transaction writes child rows before their event, so each event insert
# searches every child table for its sequence. Without the index the search
# scans the table, and each event costs time in proportion to the run so far.
def schema_script() -> str:
    """Return the trusted SQL that defines the current execution database."""
    return files("mase").joinpath("schema.sql").read_text()


def apply_schema(connection: sqlite3.Connection, script: str) -> None:
    """Create the schema in an idle empty database and verify it before commit."""
    if connection.in_transaction:
        raise StoreUnavailable("Schema creation requires an idle connection.")
    connection.execute("BEGIN IMMEDIATE")
    try:
        if connection.execute("PRAGMA user_version").fetchone()[0] != 0:
            raise StoreUnavailable("New database has an unexpected schema version.")
        # executescript would commit this transaction before running the SQL.
        for statement in _statements(script):
            connection.execute(statement)
        verify_schema(connection, script)
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        connection.commit()
    finally:
        # Roll back schema changes on SQL errors and interrupted Python execution.
        if connection.in_transaction:
            connection.rollback()


def verify_schema(connection: sqlite3.Connection, script: str) -> None:
    """Require every stored table and index to equal its declared statement.

    Compare the declared SQL so keys, checks, and partial indexes cannot be
    replaced with constraints that enforce weaker relationships.
    """
    declared = {_object_name(item): _normalized(item) for item in _statements(script)}
    stored = {
        cast(str, row[0]): _normalized(cast(str, row[1]))
        for row in connection.execute(
            "SELECT name, sql FROM sqlite_schema WHERE sql IS NOT NULL"
        )
    }
    if stored != declared:
        raise StoreUnavailable("Database schema differs from the declared schema.")
    strict = {row[1] for row in connection.execute("PRAGMA table_list") if row[5] == 1}
    tables = {name for name, sql in declared.items() if sql.startswith("CREATE TABLE")}
    if not tables.issubset(strict):
        raise StoreUnavailable("Database tables must use strict typing.")
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise StoreUnavailable("Database contains invalid foreign keys.")


class Store:
    """Own one connection and serialize transactions within this process.

    Use transaction() for every database read and write. Each Store has its own
    lock. SQLite serializes writers that use separate connections. The local OS
    user controls the database path and its parent directories. The immediate
    parent must be a private directory with no group or other permissions.
    """

    def __init__(self, path: Path, *, create: bool = False) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._closed = False
        self._writer_epoch: int | None = None
        self._prepare_path(path, create=create)
        try:
            self._verify_file_modes()
            self._connection = sqlite3.connect(
                path, isolation_level=None, check_same_thread=False, timeout=5.0
            )
        except (sqlite3.Error, OSError) as exc:
            raise StoreUnavailable("Cannot open the execution database.") from exc
        self._connection.row_factory = sqlite3.Row
        initialized = False
        try:
            self._configure()
            script = schema_script()
            if create:
                apply_schema(self._connection, script)
            elif (
                self._connection.execute("PRAGMA user_version").fetchone()[0]
                != SCHEMA_VERSION
            ):
                raise StoreUnavailable("Database schema version is unsupported.")
            verify_schema(self._connection, script)
            self._verify_file_modes()
            initialized = True
        except (sqlite3.Error, OSError) as exc:
            raise StoreUnavailable("Cannot initialize the execution database.") from exc
        finally:
            if not initialized:
                self._connection.close()
                self._closed = True

    @staticmethod
    def _prepare_path(path: Path, *, create: bool) -> None:
        try:
            parent_mode = path.parent.lstat().st_mode
            if not stat.S_ISDIR(parent_mode) or stat.S_IMODE(parent_mode) & 0o077:
                raise StoreUnavailable("Database parent must be a private directory.")
            if create:
                descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(descriptor)
            mode = path.lstat().st_mode
        except OSError as exc:
            raise StoreUnavailable("Database path is unavailable.") from exc
        if not stat.S_ISREG(mode):
            raise StoreUnavailable("Database path must name a regular file.")
        if stat.S_IMODE(mode) != 0o600:
            raise StoreUnavailable("Database file must have mode 0600.")

    def _verify_file_modes(self) -> None:
        for path in (
            self.path,
            Path(str(self.path) + "-wal"),
            Path(str(self.path) + "-shm"),
        ):
            if path.exists() or path.is_symlink():
                info = path.lstat()
                mode = info.st_mode
                if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o600:
                    raise StoreUnavailable("SQLite files must have mode 0600.")
                if info.st_nlink != 1:
                    raise StoreUnavailable(
                        "SQLite files must have one filesystem link."
                    )

    def _configure(self) -> None:
        self._connection.execute("PRAGMA journal_mode = WAL")
        self._connection.execute("PRAGMA synchronous = FULL")
        self._connection.execute("PRAGMA foreign_keys = ON")
        for name, expected in (
            ("journal_mode", "wal"),
            ("synchronous", 2),
            ("foreign_keys", 1),
        ):
            if self._connection.execute(f"PRAGMA {name}").fetchone()[0] != expected:
                raise StoreUnavailable("Required SQLite setting is unavailable.")

    @contextmanager
    def transaction(self) -> Generator[sqlite3.Connection]:
        """Yield the connection and commit once after the caller succeeds.

        Roll back all changes if the caller raises. Wrap SQLite faults in
        StoreUnavailable and preserve the original exception as its cause.
        """
        with self._lock:
            if self._closed:
                raise StoreUnavailable("Execution database is closed.")
            try:
                self._connection.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise StoreUnavailable(
                    "Cannot begin the database transaction."
                ) from exc
            try:
                if self._writer_epoch is not None:
                    row = self._connection.execute(
                        "SELECT value FROM metadata WHERE key='runner_epoch'"
                    ).fetchone()
                    if row is None or load_stored(row[0]) != self._writer_epoch:
                        raise StoreUnavailable("Runner writer epoch is stale")
                yield self._connection
                self._connection.commit()
            except sqlite3.Error as exc:
                self._connection.rollback()
                raise StoreUnavailable("Database transaction failed.") from exc
            finally:
                # This also rolls back when cancellation or caller code raises.
                if self._connection.in_transaction:
                    self._connection.rollback()

    def bind_writer_epoch(self, epoch: int) -> None:
        """Fence future transactions when a later runner claims the execution."""
        if type(epoch) is not int or epoch < 1:
            raise ValueError("Writer epoch must be a positive integer")
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT value FROM metadata WHERE key='runner_epoch'"
            ).fetchone()
            if row is None or load_stored(row[0]) != epoch:
                raise StoreUnavailable("Writer epoch differs from the current owner")
        self._writer_epoch = epoch

    def require_runner(self, connection: sqlite3.Connection) -> None:
        """Require an owner for participant mutations in resumable executions."""
        row = connection.execute(
            "SELECT value FROM metadata WHERE key='runner_epoch'"
        ).fetchone()
        if row is not None and (
            self._writer_epoch is None or load_stored(row[0]) != self._writer_epoch
        ):
            raise StoreUnavailable("Resumable execution requires its current runner")

    def close(self) -> None:
        """Close the database after active transactions finish."""
        with self._lock:
            if not self._closed:
                self._connection.close()
                self._closed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()


def _metadata_integer(connection: sqlite3.Connection, key: str) -> int:
    row = connection.execute(
        "SELECT value FROM metadata WHERE key=?", (key,)
    ).fetchone()
    value = None if row is None else load_stored(row[0])
    if type(value) is not int or value < 0:
        raise StoreUnavailable("Stored evidence counter is invalid.")
    return value


def resolve_evidence_capacity(declared: int | None, directory: Path) -> int:
    """Return the capacity of each evidence log for a new run.

    A declared capacity is used as given. Without one, the world log and the
    accounting log share the free space of the file system that holds
    `directory`, less `FREE_DISK_MARGIN_PERCENT`. Raise
    `EvidenceCapacityExhausted` when that share is below the minimum.
    """
    if declared is not None:
        return declared
    free = shutil.disk_usage(directory).free
    capacity = free * (100 - FREE_DISK_MARGIN_PERCENT) // 100 // 2
    if capacity < MIN_EVIDENCE_BYTES:
        raise EvidenceCapacityExhausted("The run folder has too little free space.")
    return capacity


def evidence_capacity(connection: sqlite3.Connection) -> int:
    """Return the capacity that each evidence log of the execution has."""
    return _metadata_integer(connection, "evidence_capacity_bytes")


def retained_evidence_bytes(connection: sqlite3.Connection) -> int:
    """Return the bytes that the world and accounting logs retain together."""
    accounting = connection.execute(
        "SELECT 1 FROM metadata WHERE key='accounting_retained_bytes'"
    ).fetchone()
    return _metadata_integer(connection, "retained_event_bytes") + (
        0
        if accounting is None
        else _metadata_integer(connection, "accounting_retained_bytes")
    )


def initialize_evidence(connection: sqlite3.Connection, capacity_bytes: int) -> None:
    """Record the declared world evidence capacity before the first event."""
    for key, value in (
        ("evidence_capacity_bytes", capacity_bytes),
        ("retained_event_bytes", 0),
    ):
        connection.execute(
            "INSERT INTO metadata VALUES (?, ?)", (key, canonical_bytes(value))
        )


def event_hash(
    sequence: int, kind: str, encoded_payload: bytes, previous_hash: str
) -> str:
    """Return the hash of an event from its already canonical payload bytes.

    The bytes equal the canonical form of the event without its hash: RFC
    8785 orders these keys as written, so the payload is not encoded again.
    """
    return hashlib.sha256(
        b"".join(
            (
                b'{"kind":',
                canonical_bytes(kind),
                b',"payload":',
                encoded_payload,
                b',"previous_hash":',
                canonical_bytes(previous_hash),
                b',"sequence":',
                str(sequence).encode("ascii"),
                b"}",
            )
        )
    ).hexdigest()


def append_event(connection: sqlite3.Connection, kind: str, payload: JsonValue) -> int:
    """Append one hash-linked event in the caller's transaction."""
    if not connection.in_transaction:
        raise StoreUnavailable("Appending an event requires an active transaction.")
    encoded_payload = canonical_bytes(payload)
    if len(encoded_payload) > MAX_EVENT_BYTES:
        raise StoreUnavailable("Event payload exceeds the 4 MiB byte limit.")
    status_row = connection.execute(
        "SELECT value FROM metadata WHERE key='status'"
    ).fetchone()
    terminal = (
        kind in _TERMINAL_EVENT_KINDS
        and status_row is not None
        and load_stored(status_row[0]) in ("draining", "frozen")
    )
    capacity = _metadata_integer(connection, "evidence_capacity_bytes")
    limit = capacity if terminal else capacity - TERMINAL_EVENT_RESERVE_BYTES
    retained_bytes = (
        _metadata_integer(connection, "retained_event_bytes")
        + len(encoded_payload)
        + 512
    )
    if retained_bytes > limit:
        raise EvidenceCapacityExhausted("World event retention capacity is exhausted.")
    previous = connection.execute(
        "SELECT sequence, event_hash FROM events ORDER BY sequence DESC LIMIT 1"
    ).fetchone()
    sequence = cast(int, previous["sequence"]) + 1 if previous is not None else 1
    previous_hash = (
        cast(str, previous["event_hash"]) if previous is not None else "0" * 64
    )
    connection.execute(
        "INSERT INTO events(sequence, kind, payload, previous_hash, event_hash) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            sequence,
            kind,
            encoded_payload,
            previous_hash,
            event_hash(sequence, kind, encoded_payload, previous_hash),
        ),
    )
    connection.execute(
        "UPDATE metadata SET value=? WHERE key='retained_event_bytes'",
        (canonical_bytes(retained_bytes),),
    )
    return sequence


def append_effects(
    connection: sqlite3.Connection,
    kind: str,
    fields: dict[str, JsonValue],
    effects: list[JsonValue],
) -> int:
    """Append one event that holds `fields` and `effects`; return its sequence.

    Effects beyond `EFFECT_PART_BYTES` go to `effects.part` events directly
    after the event, and the event names their count in `parts`. The effects
    keep the event's sequence, so readers treat the parts as one event.
    """
    chunks: list[list[JsonValue]] = [[]]
    size = 0
    for effect in effects:
        encoded = len(canonical_bytes(effect)) + 1
        if chunks[-1] and size + encoded > EFFECT_PART_BYTES:
            chunks.append([])
            size = 0
        chunks[-1].append(effect)
        size += encoded
    head: dict[str, JsonValue] = {**fields, "effects": chunks[0]}
    if len(chunks) > 1:
        head["parts"] = len(chunks) - 1
    sequence = append_event(connection, kind, head)
    for chunk in chunks[1:]:
        append_event(connection, EFFECT_PART_KIND, {"effects": chunk})
    return sequence
