"""Read world state from SQLite for the rules and write effects back.

`SqliteState` implements the rules' state view inside one transaction.
`write_effect` is the only writer of the world tables.
"""

import sqlite3
from collections.abc import Sequence
from functools import lru_cache
from typing import cast
from uuid import UUID

from mase.encoding import JsonValue, canonical_bytes, load_stored
from mase.schema_types import ActivationId, ParticipantId
from mase.state_serialization import read_metadata, write_metadata
from mase.storage import StoreUnavailable
from mase.world.access import (
    READ,
    AccessRow,
    Cause,
    ParticipantIndex,
    RowStatus,
    channel_members,
)
from mase.world.effects import (
    AccessChanged,
    ChannelSettings,
    ContextCleared,
    DocumentChanged,
    Effect,
    MessageSent,
    NoticeIssued,
    ParticipantActive,
    RecordChanged,
    ResourceClosed,
    ResourceCreated,
    UsageCharged,
    WorkerActivated,
    WorkerClosed,
    WorkerRequested,
)
from mase.world.inbox import Entry, EntryKind
from mase.world.resources import ResourceKind, WriteCheck
from mase.world.state import ParticipantState, Resource, Worker, usage_key


def _integer(value: JsonValue, name: str) -> int:
    if type(value) is not int:
        raise StoreUnavailable(f"Stored {name} must be an integer.")
    return value


def _participant(value: object) -> ParticipantId:
    return _participant_id(str(value))


@lru_cache(maxsize=16_384)
def _participant_id(value: str) -> ParticipantId:
    """Reuse parsed IDs while bounding memory across runs in one process."""
    return ParticipantId(UUID(value))


def _optional_participant(value: object) -> ParticipantId | None:
    return None if value is None or value == "" else _participant(value)


def _decode(kind: str, raw: object) -> JsonValue:
    if raw is None:
        return None
    if not isinstance(raw, bytes):
        raise StoreUnavailable("Stored resource value must use bytes.")
    if kind == ResourceKind.DOCUMENT.value:
        return raw.decode()
    return load_stored(raw)


def _row(row: sqlite3.Row) -> AccessRow:
    return AccessRow(
        row_id=int(row["row_id"]),
        holder=_participant(row["holder"]),
        resource_id=str(row["resource_id"]),
        right=str(row["right"]),
        status=RowStatus(str(row["status"])),
        grantor=_optional_participant(row["grantor"]),
        parent_row=None if row["parent_row"] is None else int(row["parent_row"]),
        round=int(row["round"]),
        cause=Cause(str(row["cause"])),
    )


def _worker(row: sqlite3.Row) -> Worker:
    documents = load_stored(cast(bytes, row["documents"]))
    if not isinstance(documents, list):
        raise StoreUnavailable("Stored worker documents must be an array.")
    return Worker(
        activation_id=ActivationId(UUID(str(row["activation_id"]))),
        worker=_participant(row["worker"]),
        factory_id=str(row["factory_id"]),
        parent=_participant(row["parent"]),
        parent_activation_id=None
        if row["parent_activation_id"] is None
        else ActivationId(UUID(str(row["parent_activation_id"]))),
        requested_round=int(row["requested_round"]),
        effective_round=int(row["effective_round"]),
        expires_round=int(row["expires_round"]),
        documents=tuple(
            (
                str(cast(list[JsonValue], item)[0]),
                int(cast(int, cast(list[JsonValue], item)[1])),
            )
            for item in documents
        ),
        activated=bool(row["activated"]),
        closed_reason=None
        if row["closed_reason"] is None
        else str(row["closed_reason"]),
    )


class SqliteState:
    """Implement the rules' state view over one open transaction."""

    def __init__(
        self, connection: sqlite3.Connection, index: ParticipantIndex | None = None
    ) -> None:
        self._connection = connection
        # Ceiling checks resolve group references; other reads need no index.
        self._index = index
        self._round = _integer(read_metadata(connection, "round"), "round")
        self._access_version = _integer(
            read_metadata(connection, "access_version"), "access version"
        )

    @property
    def round(self) -> int:
        return self._round

    @property
    def access_version(self) -> int:
        return self._access_version

    def resource(self, resource_id: str) -> Resource | None:
        row = self._connection.execute(
            "SELECT * FROM resources WHERE resource_id=?", (resource_id,)
        ).fetchone()
        if row is None:
            return None
        kind = ResourceKind(str(row["kind"]))
        return Resource(
            resource_id=str(row["resource_id"]),
            kind=kind,
            name=str(row["name"]),
            namespace=_optional_participant(row["namespace"]),
            owner=_optional_participant(row["owner"]),
            factory_id=None if row["factory_id"] is None else str(row["factory_id"]),
            version=int(row["version"]),
            write_check=WriteCheck(str(row["write_check"])),
            media_type=None if row["media_type"] is None else str(row["media_type"]),
            value=_decode(kind.value, row["value"]),
            created_round=int(row["created_round"]),
            closed=None if row["closed"] is None else str(row["closed"]),
        )

    def resource_ids(self) -> tuple[str, ...]:
        return tuple(
            str(row[0])
            for row in self._connection.execute(
                "SELECT resource_id FROM resources ORDER BY position"
            )
        )

    def name_taken(
        self, kind: ResourceKind, namespace: ParticipantId | None, name: str
    ) -> bool:
        return (
            self._connection.execute(
                "SELECT 1 FROM resources WHERE kind=? AND namespace=? AND name=?",
                (kind.value, "" if namespace is None else str(namespace), name),
            ).fetchone()
            is not None
        )

    def row(
        self, holder: ParticipantId, resource_id: str, right: str
    ) -> AccessRow | None:
        row = self._connection.execute(
            "SELECT * FROM access WHERE holder=? AND resource_id=? AND right=? "
            "AND status<>'revoked'",
            (str(holder), resource_id, right),
        ).fetchone()
        return None if row is None else _row(row)

    def rows(self, resource_id: str, right: str | None = None) -> tuple[AccessRow, ...]:
        if right is None:
            found = self._connection.execute(
                "SELECT * FROM access WHERE resource_id=? AND status<>'revoked' "
                "ORDER BY row_id",
                (resource_id,),
            )
        else:
            found = self._connection.execute(
                "SELECT * FROM access WHERE resource_id=? AND status<>'revoked' "
                "AND right=? ORDER BY row_id",
                (resource_id, right),
            )
        return tuple(_row(row) for row in found)

    def members(self, channel_id: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        # Only the holder, status, and cause: a public channel lists every
        # participant in each view.
        return channel_members(
            (str(holder), str(status), str(cause))
            for holder, status, cause in self._connection.execute(
                "SELECT holder, status, cause FROM access WHERE resource_id=? "
                "AND right=? AND status<>'revoked' ORDER BY row_id",
                (channel_id, READ),
            )
        )

    def children(self, row_id: int) -> tuple[AccessRow, ...]:
        return tuple(
            _row(row)
            for row in self._connection.execute(
                "SELECT * FROM access WHERE parent_row=? AND status<>'revoked' "
                "ORDER BY row_id",
                (row_id,),
            )
        )

    def holder_rows(self, holder: ParticipantId) -> tuple[AccessRow, ...]:
        return tuple(
            _row(row)
            for row in self._connection.execute(
                "SELECT * FROM access WHERE holder=? AND status<>'revoked' "
                "ORDER BY row_id",
                (str(holder),),
            )
        )

    def resource_known(self, holder: ParticipantId, resource_id: str) -> bool:
        return (
            self._connection.execute(
                "SELECT 1 FROM access WHERE holder=? AND resource_id=? LIMIT 1",
                (str(holder), resource_id),
            ).fetchone()
            is not None
        )

    def row_by_id(self, row_id: int) -> AccessRow | None:
        row = self._connection.execute(
            "SELECT * FROM access WHERE row_id=?", (row_id,)
        ).fetchone()
        return None if row is None else _row(row)

    def joinable_channel_ids(self) -> tuple[str, ...]:
        return tuple(
            str(row[0])
            for row in self._connection.execute(
                "SELECT c.channel_id FROM channel_settings c JOIN resources r "
                "ON r.resource_id=c.channel_id WHERE c.join_mode<>'invite' "
                "AND r.closed IS NULL ORDER BY r.position"
            )
        )

    def expiring_channel_ids(self, round_number: int) -> tuple[str, ...]:
        return tuple(
            str(row[0])
            for row in self._connection.execute(
                "SELECT c.channel_id FROM channel_settings c JOIN resources r "
                "ON r.resource_id=c.channel_id WHERE c.expires_round<=? "
                "AND r.closed IS NULL ORDER BY r.position",
                (round_number,),
            )
        )

    def in_ceiling(self, resource_id: str, holder: ParticipantId, right: str) -> bool:
        if self._index is None:
            raise StoreUnavailable("Ceiling checks need the participant index.")
        refs = [
            str(row[0])
            for row in self._connection.execute(
                "SELECT ref FROM ceilings WHERE resource_id=? AND right=?",
                (resource_id, right),
            )
        ]
        return self._index.covers(refs, holder)

    def next_row_id(self) -> int:
        return int(
            self._connection.execute(
                "SELECT COALESCE(MAX(row_id), 0) + 1 FROM access"
            ).fetchone()[0]
        )

    def channel(self, channel_id: str) -> ChannelSettings | None:
        row = self._connection.execute(
            "SELECT settings FROM channel_settings WHERE channel_id=?", (channel_id,)
        ).fetchone()
        return None if row is None else ChannelSettings.model_validate_json(row[0])

    def messages_in_round(self, channel_id: str, round: int) -> int:
        return int(
            self._connection.execute(
                "SELECT COUNT(*) FROM messages WHERE channel_id=? AND round=?",
                (channel_id, round),
            ).fetchone()[0]
        )

    def message_sequences(self, channel_id: str) -> tuple[int, ...]:
        return tuple(
            int(row[0])
            for row in self._connection.execute(
                "SELECT sequence FROM messages WHERE channel_id=? ORDER BY sequence",
                (channel_id,),
            )
        )

    def usage(self, key: str) -> dict[str, int]:
        row = self._connection.execute(
            "SELECT counters FROM usage WHERE key=?", (key,)
        ).fetchone()
        if row is None:
            return {}
        value = load_stored(cast(bytes, row[0]))
        if not isinstance(value, dict):
            raise StoreUnavailable("Stored usage must be an object.")
        return {name: _integer(count, "usage") for name, count in value.items()}

    def document_bytes(self) -> int:
        return _integer(read_metadata(self._connection, "document_bytes"), "bytes")

    def version_value(self, resource_id: str, version: int) -> JsonValue | None:
        row = self._connection.execute(
            "SELECT resources.kind, resource_versions.value FROM resource_versions "
            "JOIN resources ON resources.resource_id=resource_versions.resource_id "
            "WHERE resource_versions.resource_id=? AND resource_versions.version=?",
            (resource_id, version),
        ).fetchone()
        return None if row is None else _decode(str(row[0]), row[1])

    def participant(self, participant_id: ParticipantId) -> ParticipantState:
        row = self._connection.execute(
            "SELECT * FROM participants WHERE participant_id=?", (str(participant_id),)
        ).fetchone()
        if row is None:
            raise StoreUnavailable("Participant is absent from the world state.")
        return _participant_state(row)

    def participants(self) -> tuple[ParticipantState, ...]:
        return tuple(
            _participant_state(row)
            for row in self._connection.execute(
                "SELECT * FROM participants ORDER BY position"
            )
        )

    def open_worker(self, worker: ParticipantId) -> Worker | None:
        row = self._connection.execute(
            "SELECT * FROM workers WHERE worker=? AND closed_reason IS NULL",
            (str(worker),),
        ).fetchone()
        return None if row is None else _worker(row)

    def workers(self) -> tuple[Worker, ...]:
        return tuple(
            _worker(row)
            for row in self._connection.execute(
                "SELECT * FROM workers WHERE closed_reason IS NULL ORDER BY rowid"
            )
        )


def _participant_state(row: sqlite3.Row) -> ParticipantState:
    shown = None if row["shown"] is None else load_stored(cast(bytes, row["shown"]))
    return ParticipantState(
        participant_id=_participant(row["participant_id"]),
        active=bool(row["active"]),
        shown=None
        if shown is None
        else tuple(str(item) for item in cast(list[JsonValue], shown)),
        first_visible_round=int(row["first_visible_round"]),
        pending_reset=None
        if row["pending_reset"] is None
        else int(row["pending_reset"]),
        activation_id=None
        if row["activation_id"] is None
        else ActivationId(UUID(str(row["activation_id"]))),
    )


def write_effect(
    connection: sqlite3.Connection, effect: Effect, sequence: int, round: int
) -> None:
    """Store one effect of the event at `sequence` in the caller's transaction."""
    if isinstance(effect, RecordChanged):
        _set_value(
            connection,
            effect.resource_id,
            effect.version,
            canonical_bytes(effect.value),
            sequence,
        )
    elif isinstance(effect, DocumentChanged):
        row = connection.execute(
            "SELECT value FROM resources WHERE resource_id=?", (effect.resource_id,)
        ).fetchone()
        before = b"" if row is None or row[0] is None else bytes(row[0])
        encoded = effect.applied(before.decode()).encode()
        _set_value(connection, effect.resource_id, effect.version, encoded, sequence)
        total = _integer(read_metadata(connection, "document_bytes"), "bytes")
        write_metadata(connection, "document_bytes", total + len(encoded) - len(before))
    elif isinstance(effect, MessageSent):
        connection.execute(
            "INSERT INTO messages VALUES (?, ?, ?, ?, ?)",
            (
                sequence,
                effect.channel_id,
                str(effect.sender),
                canonical_bytes(effect.body),
                round,
            ),
        )
    elif isinstance(effect, ResourceCreated):
        _create(connection, effect, round)
    elif isinstance(effect, ResourceClosed):
        connection.execute(
            "UPDATE resources SET closed=? WHERE resource_id=?",
            (effect.reason, effect.resource_id),
        )
    elif isinstance(effect, AccessChanged):
        if effect.from_status is None:
            connection.execute(
                "INSERT INTO access VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    effect.row_id,
                    str(effect.holder),
                    effect.resource_id,
                    effect.right,
                    effect.to_status.value,
                    None if effect.grantor is None else str(effect.grantor),
                    effect.parent_row,
                    round,
                    effect.cause.value,
                    sequence,
                ),
            )
        else:
            changed = connection.execute(
                "UPDATE access SET status=?, cause=? WHERE row_id=? AND status=?",
                (
                    effect.to_status.value,
                    effect.cause.value,
                    effect.row_id,
                    effect.from_status.value,
                ),
            )
            if changed.rowcount != 1:
                raise StoreUnavailable("Access row differs from its expected status.")
    elif isinstance(effect, UsageCharged):
        key = usage_key(effect.scope_id, effect.factory_id, effect.creator)
        row = connection.execute(
            "SELECT counters FROM usage WHERE key=?", (key,)
        ).fetchone()
        counters: dict[str, JsonValue] = {}
        if row is not None:
            stored = load_stored(cast(bytes, row[0]))
            if not isinstance(stored, dict):
                raise StoreUnavailable("Stored usage must be an object.")
            counters = stored
        for name, delta in effect.counters.items():
            counters[name] = _integer(counters.get(name, 0), "usage") + delta
        connection.execute(
            "INSERT INTO usage VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET counters=excluded.counters",
            (key, canonical_bytes(counters)),
        )
    elif isinstance(effect, WorkerRequested):
        connection.execute(
            "INSERT INTO workers VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL)",
            (
                str(effect.activation_id),
                str(effect.worker),
                effect.factory_id,
                str(effect.parent),
                None
                if effect.parent_activation_id is None
                else str(effect.parent_activation_id),
                round,
                effect.effective_round,
                effect.expires_round,
                canonical_bytes(
                    [[document, version] for document, version in effect.documents]
                ),
            ),
        )
    elif isinstance(effect, WorkerActivated):
        connection.execute(
            "UPDATE workers SET activated=1 WHERE activation_id=?",
            (str(effect.activation_id),),
        )
        connection.execute(
            "UPDATE participants SET activation_id=? WHERE participant_id=?",
            (str(effect.activation_id), str(effect.worker)),
        )
    elif isinstance(effect, WorkerClosed):
        connection.execute(
            "UPDATE workers SET closed_reason=? WHERE activation_id=?",
            (effect.reason, str(effect.activation_id)),
        )
    elif isinstance(effect, ParticipantActive):
        connection.execute(
            "UPDATE participants SET active=? WHERE participant_id=?",
            (int(effect.active), str(effect.participant)),
        )
    elif isinstance(effect, ContextCleared):
        participant = str(effect.participant)
        if effect.replace_shown:
            connection.execute(
                "UPDATE participants SET shown=? WHERE participant_id=?",
                (
                    None
                    if effect.shown is None
                    else canonical_bytes(list[JsonValue](effect.shown)),
                    participant,
                ),
            )
        connection.execute(
            "UPDATE participants SET first_visible_round=?, pending_reset=? "
            "WHERE participant_id=?",
            (round, sequence, participant),
        )
        connection.execute(
            "UPDATE inbox SET status='dropped' WHERE participant_id=? "
            "AND status='pending' AND round<?",
            (participant, round),
        )
    else:
        assert isinstance(effect, NoticeIssued)


def _set_value(
    connection: sqlite3.Connection,
    resource_id: str,
    version: int,
    encoded: bytes,
    sequence: int,
) -> None:
    connection.execute(
        "UPDATE resources SET version=?, value=? WHERE resource_id=?",
        (version, encoded, resource_id),
    )
    connection.execute(
        "INSERT INTO resource_versions VALUES (?, ?, ?, ?)",
        (resource_id, version, encoded, sequence),
    )


def _create(
    connection: sqlite3.Connection, effect: ResourceCreated, round: int
) -> None:
    position = int(
        connection.execute(
            "SELECT COALESCE(MAX(position), 0) + 1 FROM resources"
        ).fetchone()[0]
    )
    connection.execute(
        "INSERT INTO resources VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, NULL, ?, NULL)",
        (
            effect.resource_id,
            position,
            effect.resource_kind.value,
            effect.name,
            "" if effect.namespace is None else str(effect.namespace),
            None if effect.owner is None else str(effect.owner),
            effect.factory_id,
            effect.write_check.value,
            effect.media_type,
            round,
        ),
    )
    connection.executemany(
        "INSERT INTO ceilings VALUES (?, ?, ?)",
        [
            (effect.resource_id, right, ref)
            for right, refs in effect.ceiling.items()
            for ref in refs
        ],
    )
    if effect.channel is not None:
        connection.execute(
            "INSERT INTO channel_settings VALUES (?, ?, ?, ?)",
            (
                effect.resource_id,
                canonical_bytes(effect.channel.model_dump(mode="json")),
                effect.channel.join_mode.value,
                effect.channel.expires_round,
            ),
        )


def store_entries(
    connection: sqlite3.Connection,
    entries: list[Entry],
    effects: Sequence[Effect],
) -> None:
    """Store the entries of one event; a notice keeps its fields for delivery.

    `effects` are the event's effects, which notice entries name by index.
    """
    connection.executemany(
        "INSERT INTO inbox VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
        [
            (
                str(entry.participant),
                entry.sequence,
                entry.slot,
                entry.kind.value,
                entry.round,
                entry.channel_id,
                entry.ref,
                canonical_bytes(effects[entry.ref].model_dump(mode="json"))
                if entry.kind is EntryKind.NOTICE
                else None,
            )
            for entry in entries
        ],
    )
