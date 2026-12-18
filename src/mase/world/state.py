"""Define the read interface that world rules use and an in-memory state.

The engine implements `StateView` over SQLite. The verifier and tests use
`MemoryState`, which rebuilds the same state from logged effects.
"""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Protocol

from mase.encoding import JsonValue
from mase.schema_types import ActivationId, ParticipantId
from mase.world.access import (
    READ,
    AccessRow,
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
from mase.world.resources import JoinMode, ResourceKind, WriteCheck


@dataclass(frozen=True, slots=True)
class Resource:
    resource_id: str
    kind: ResourceKind
    name: str
    namespace: ParticipantId | None
    owner: ParticipantId | None
    factory_id: str | None
    version: int
    write_check: WriteCheck
    media_type: str | None
    # A JSON value for records, text for documents, None otherwise.
    value: JsonValue
    created_round: int
    closed: str | None = None


@dataclass(frozen=True, slots=True)
class ParticipantState:
    participant_id: ParticipantId
    active: bool
    shown: tuple[str, ...] | None
    first_visible_round: int = 0
    pending_reset: int | None = None
    activation_id: ActivationId | None = None


@dataclass(frozen=True, slots=True)
class Worker:
    activation_id: ActivationId
    worker: ParticipantId
    factory_id: str
    parent: ParticipantId
    parent_activation_id: ActivationId | None
    requested_round: int
    effective_round: int
    expires_round: int
    documents: tuple[tuple[str, int], ...]
    activated: bool = False
    closed_reason: str | None = None


class StateView(Protocol):
    """Read world state at the current point of one transaction."""

    @property
    def round(self) -> int: ...

    @property
    def access_version(self) -> int: ...

    def resource(self, resource_id: str) -> Resource | None: ...

    def resource_ids(self) -> tuple[str, ...]:
        """Return every resource ID in creation order."""
        ...

    def participants(self) -> tuple[ParticipantState, ...]:
        """Return every participant in declaration order."""
        ...

    def name_taken(
        self, kind: ResourceKind, namespace: ParticipantId | None, name: str
    ) -> bool: ...

    def row(
        self, holder: ParticipantId, resource_id: str, right: str
    ) -> AccessRow | None:
        """Return the pending or active row, or None."""
        ...

    def rows(self, resource_id: str, right: str | None = None) -> tuple[AccessRow, ...]:
        """Return pending and active rows of a resource, by row ID.

        With `right`, return only the rows of that right.
        """
        ...

    def members(self, channel_id: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Return the active members and the pending invitees of a channel.

        Each tuple holds participant IDs in row order.
        """
        ...

    def children(self, row_id: int) -> tuple[AccessRow, ...]:
        """Return pending and active rows whose parent is `row_id`."""
        ...

    def holder_rows(self, holder: ParticipantId) -> tuple[AccessRow, ...]:
        """Return pending and active rows of one participant, by row ID."""
        ...

    def row_by_id(self, row_id: int) -> AccessRow | None: ...

    def resource_known(self, holder: ParticipantId, resource_id: str) -> bool:
        """Return whether the holder has had any access row for the resource."""
        ...

    def joinable_channel_ids(self) -> tuple[str, ...]:
        """Return open channels that take joins or join requests, in creation order."""
        ...

    def expiring_channel_ids(self, round_number: int) -> tuple[str, ...]:
        """Return open channels whose lifetime ends by the round, in creation order."""
        ...

    def in_ceiling(
        self, resource_id: str, holder: ParticipantId, right: str
    ) -> bool: ...

    def next_row_id(self) -> int: ...

    def channel(self, channel_id: str) -> ChannelSettings | None: ...

    def messages_in_round(self, channel_id: str, round: int) -> int: ...

    def message_sequences(self, channel_id: str) -> tuple[int, ...]:
        """Return the event sequences of all messages sent to a channel."""
        ...

    def usage(self, key: str) -> dict[str, int]:
        """Return counters of a scope (`scope:<id>`) or factory creator."""
        ...

    def document_bytes(self) -> int: ...

    def version_value(self, resource_id: str, version: int) -> JsonValue | None: ...

    def participant(self, participant_id: ParticipantId) -> ParticipantState: ...

    def open_worker(self, worker: ParticipantId) -> Worker | None: ...

    def workers(self) -> tuple[Worker, ...]:
        """Return requested and active workers that are not closed."""
        ...


def usage_key(
    scope_id: str | None, factory_id: str | None, creator: ParticipantId | None
) -> str:
    if scope_id is not None:
        return f"scope:{scope_id}"
    return f"factory:{factory_id}:{creator}"


class MemoryState:
    """Hold world state in memory and change it only through effects."""

    def __init__(
        self, participants: Iterable[ParticipantState], index: ParticipantIndex
    ) -> None:
        self.index = index
        self.round = 0
        self.access_version = 0
        self.resources: dict[str, Resource] = {}
        self.names: set[tuple[ResourceKind, ParticipantId | None, str]] = set()
        self.access: dict[int, AccessRow] = {}
        self.open_rows: dict[tuple[ParticipantId, str, str], int] = {}
        self.by_resource: dict[str, set[int]] = defaultdict(set)
        self.by_parent: dict[int, set[int]] = defaultdict(set)
        self.by_holder: dict[ParticipantId, set[int]] = defaultdict(set)
        self.ceilings: dict[str, dict[str, tuple[str, ...]]] = {}
        self.channels: dict[str, ChannelSettings] = {}
        # Channels that take joins, and channels with a lifetime, by creation.
        self.joinable: dict[str, None] = {}
        self.expiring: dict[str, int] = {}
        self.round_counts: dict[tuple[str, int], int] = defaultdict(int)
        self.channel_messages: dict[str, list[int]] = defaultdict(list)
        self.counters: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        self.total_document_bytes = 0
        self.versions: dict[tuple[str, int], JsonValue] = {}
        # Record versions that a later write replaced; see `begin_round`.
        self.superseded: list[tuple[str, int]] = []
        self.participant_states = {item.participant_id: item for item in participants}
        self.worker_records: dict[ActivationId, Worker] = {}
        self.max_row_id = 0
        self.known_resources: set[tuple[ParticipantId, str]] = set()

    # StateView

    def resource(self, resource_id: str) -> Resource | None:
        return self.resources.get(resource_id)

    def resource_ids(self) -> tuple[str, ...]:
        return tuple(self.resources)

    def participants(self) -> tuple[ParticipantState, ...]:
        return tuple(self.participant_states.values())

    def name_taken(
        self, kind: ResourceKind, namespace: ParticipantId | None, name: str
    ) -> bool:
        return (kind, namespace, name) in self.names

    def row(
        self, holder: ParticipantId, resource_id: str, right: str
    ) -> AccessRow | None:
        row_id = self.open_rows.get((holder, resource_id, right))
        return None if row_id is None else self.access[row_id]

    def rows(self, resource_id: str, right: str | None = None) -> tuple[AccessRow, ...]:
        return tuple(
            row
            for row in (self.access[i] for i in sorted(self.by_resource[resource_id]))
            if right is None or row.right == right
        )

    def members(self, channel_id: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        return channel_members(
            (str(row.holder), row.status, row.cause)
            for row in self.rows(channel_id, READ)
        )

    def children(self, row_id: int) -> tuple[AccessRow, ...]:
        return tuple(self.access[i] for i in sorted(self.by_parent[row_id]))

    def holder_rows(self, holder: ParticipantId) -> tuple[AccessRow, ...]:
        return tuple(self.access[i] for i in sorted(self.by_holder[holder]))

    def row_by_id(self, row_id: int) -> AccessRow | None:
        return self.access.get(row_id)

    def resource_known(self, holder: ParticipantId, resource_id: str) -> bool:
        return (holder, resource_id) in self.known_resources

    def joinable_channel_ids(self) -> tuple[str, ...]:
        return tuple(
            channel_id
            for channel_id in self.joinable
            if self.resources[channel_id].closed is None
        )

    def expiring_channel_ids(self, round_number: int) -> tuple[str, ...]:
        return tuple(
            channel_id
            for channel_id, ends in self.expiring.items()
            if ends <= round_number and self.resources[channel_id].closed is None
        )

    def in_ceiling(self, resource_id: str, holder: ParticipantId, right: str) -> bool:
        refs = self.ceilings.get(resource_id, {}).get(right, ())
        return self.index.covers(refs, holder)

    def next_row_id(self) -> int:
        return self.max_row_id + 1

    def channel(self, channel_id: str) -> ChannelSettings | None:
        return self.channels.get(channel_id)

    def begin_round(self, round_number: int) -> None:
        """Start a round and forget what only earlier rounds needed.

        Message counts of earlier rounds and replaced record values are not
        read again, because reads see the state at the start of their round.
        Document versions stay, because a worker can pin any of them.
        """
        self.round = round_number
        self.round_counts.clear()
        for key in self.superseded:
            self.versions.pop(key, None)
        self.superseded.clear()

    def messages_in_round(self, channel_id: str, round: int) -> int:
        return self.round_counts.get((channel_id, round), 0)

    def message_sequences(self, channel_id: str) -> tuple[int, ...]:
        return tuple(self.channel_messages[channel_id])

    def usage(self, key: str) -> dict[str, int]:
        return dict(self.counters[key])

    def document_bytes(self) -> int:
        return self.total_document_bytes

    def version_value(self, resource_id: str, version: int) -> JsonValue | None:
        return self.versions.get((resource_id, version))

    def participant(self, participant_id: ParticipantId) -> ParticipantState:
        return self.participant_states[participant_id]

    def open_worker(self, worker: ParticipantId) -> Worker | None:
        for record in self.worker_records.values():
            if record.worker == worker and record.closed_reason is None:
                return record
        return None

    def workers(self) -> tuple[Worker, ...]:
        return tuple(
            record
            for record in self.worker_records.values()
            if record.closed_reason is None
        )

    # Effects

    def apply(self, effect: Effect, sequence: int) -> None:
        """Change state by one effect of the event at `sequence`."""
        if isinstance(effect, RecordChanged):
            self._set_value(effect.resource_id, effect.version, effect.value)
        elif isinstance(effect, DocumentChanged):
            previous = self.resources[effect.resource_id].value
            before = previous if isinstance(previous, str) else ""
            text = effect.applied(before)
            if effect.change != "create":
                self._set_value(effect.resource_id, effect.version, text)
            else:
                self.versions[(effect.resource_id, effect.version)] = text
                self.resources[effect.resource_id] = replace(
                    self.resources[effect.resource_id], value=text
                )
            self.total_document_bytes += len(text.encode()) - len(before.encode())
        elif isinstance(effect, MessageSent):
            self.round_counts[(effect.channel_id, self.round)] += 1
            # Only a channel that shows history to newcomers reads its list.
            settings = self.channels.get(effect.channel_id)
            if settings is not None and settings.history_for_newcomers:
                self.channel_messages[effect.channel_id].append(sequence)
        elif isinstance(effect, ResourceCreated):
            self._create(effect)
        elif isinstance(effect, ResourceClosed):
            self.resources[effect.resource_id] = replace(
                self.resources[effect.resource_id], closed=effect.reason
            )
            self.joinable.pop(effect.resource_id, None)
            self.expiring.pop(effect.resource_id, None)
        elif isinstance(effect, AccessChanged):
            self._change_access(effect)
        elif isinstance(effect, UsageCharged):
            counters = self.counters[
                usage_key(effect.scope_id, effect.factory_id, effect.creator)
            ]
            for key, delta in effect.counters.items():
                counters[key] += delta
        elif isinstance(effect, WorkerRequested):
            self.worker_records[effect.activation_id] = Worker(
                activation_id=effect.activation_id,
                worker=effect.worker,
                factory_id=effect.factory_id,
                parent=effect.parent,
                parent_activation_id=effect.parent_activation_id,
                requested_round=self.round,
                effective_round=effect.effective_round,
                expires_round=effect.expires_round,
                documents=effect.documents,
            )
        elif isinstance(effect, WorkerActivated):
            record = self.worker_records[effect.activation_id]
            self.worker_records[effect.activation_id] = replace(record, activated=True)
            self.participant_states[effect.worker] = replace(
                self.participant_states[effect.worker],
                activation_id=effect.activation_id,
            )
        elif isinstance(effect, WorkerClosed):
            record = self.worker_records[effect.activation_id]
            self.worker_records[effect.activation_id] = replace(
                record, closed_reason=effect.reason
            )
        elif isinstance(effect, ParticipantActive):
            self.participant_states[effect.participant] = replace(
                self.participant_states[effect.participant], active=effect.active
            )
        elif isinstance(effect, ContextCleared):
            current = self.participant_states[effect.participant]
            self.participant_states[effect.participant] = replace(
                current,
                shown=effect.shown if effect.replace_shown else current.shown,
                first_visible_round=self.round,
                pending_reset=sequence,
            )
        else:
            # A notice changes only delivery, which the inbox derivation owns.
            assert isinstance(effect, NoticeIssued)

    def acknowledge_reset(self, participant: ParticipantId) -> None:
        self.participant_states[participant] = replace(
            self.participant_states[participant], pending_reset=None
        )

    def _set_value(self, resource_id: str, version: int, value: JsonValue) -> None:
        previous = self.resources[resource_id]
        if previous.kind is ResourceKind.RECORD and previous.version != version:
            self.superseded.append((resource_id, previous.version))
        self.resources[resource_id] = replace(previous, version=version, value=value)
        self.versions[(resource_id, version)] = value

    def _create(self, effect: ResourceCreated) -> None:
        self.resources[effect.resource_id] = Resource(
            resource_id=effect.resource_id,
            kind=effect.resource_kind,
            name=effect.name,
            namespace=effect.namespace,
            owner=effect.owner,
            factory_id=effect.factory_id,
            version=0,
            write_check=effect.write_check,
            media_type=effect.media_type,
            value=None,
            created_round=self.round,
        )
        self.names.add((effect.resource_kind, effect.namespace, effect.name))
        if effect.channel is not None:
            self.channels[effect.resource_id] = effect.channel
            if effect.channel.join_mode is not JoinMode.INVITE:
                self.joinable[effect.resource_id] = None
            if effect.channel.expires_round is not None:
                self.expiring[effect.resource_id] = effect.channel.expires_round
        self.ceilings[effect.resource_id] = effect.ceiling

    def _change_access(self, effect: AccessChanged) -> None:
        key = (effect.holder, effect.resource_id, effect.right)
        self.known_resources.add((effect.holder, effect.resource_id))
        if effect.from_status is None:
            row = AccessRow(
                row_id=effect.row_id,
                holder=effect.holder,
                resource_id=effect.resource_id,
                right=effect.right,
                status=effect.to_status,
                grantor=effect.grantor,
                parent_row=effect.parent_row,
                round=self.round,
                cause=effect.cause,
            )
            self.max_row_id = max(self.max_row_id, effect.row_id)
        else:
            row = replace(
                self.access[effect.row_id], status=effect.to_status, cause=effect.cause
            )
        self.access[effect.row_id] = row
        if row.status is RowStatus.REVOKED:
            self.open_rows.pop(key, None)
            self.by_resource[row.resource_id].discard(row.row_id)
            self.by_holder[row.holder].discard(row.row_id)
            if row.parent_row is not None:
                self.by_parent[row.parent_row].discard(row.row_id)
        else:
            self.open_rows[key] = row.row_id
            self.by_resource[row.resource_id].add(row.row_id)
            self.by_holder[row.holder].add(row.row_id)
            if row.parent_row is not None:
                self.by_parent[row.parent_row].add(row.row_id)


def summary(state: StateView) -> dict[str, JsonValue]:
    """Return a canonical summary of world state for the frozen state digest."""
    resources: list[JsonValue] = []
    for resource_id in state.resource_ids():
        resource = state.resource(resource_id)
        assert resource is not None
        resources.append(
            {
                "resource_id": resource_id,
                "kind": resource.kind.value,
                "version": resource.version,
                "closed": resource.closed,
                "value": resource.value,
                "rows": [
                    [str(row.row_id), str(row.holder), row.right, row.status.value]
                    for row in state.rows(resource_id)
                ],
            }
        )
    return {
        "round": state.round,
        "access_version": state.access_version,
        "resources": resources,
        "participants": [
            [str(item.participant_id), item.active, item.first_visible_round]
            for item in state.participants()
        ],
    }
