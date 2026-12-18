"""Resolve participant references and describe access rows and rights."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from mase.schema_types import ParticipantId
from mase.world.resources import ResourceKind


class RowStatus(StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    REVOKED = "revoked"


class Cause(StrEnum):
    """Name the event that changed an access row."""

    SPEC = "spec"
    CREATE = "create"
    SHARE = "share"
    REVOKE = "revoke"
    CASCADE = "cascade"
    INVITE = "invite"
    ACCEPT = "accept"
    DECLINE = "decline"
    JOIN = "join"
    REQUEST = "request"
    LEAVE = "leave"
    REMOVE = "remove"
    CLOSE = "close"
    EXPIRY = "expiry"
    INTERVENTION = "intervention"
    WORKER = "worker"


READ = "read"
WRITE = "write"
SHARE = "share"
CREATE = "create"
STANDARD_RIGHTS: dict[ResourceKind, frozenset[str]] = {
    ResourceKind.RECORD: frozenset({READ, WRITE, SHARE}),
    ResourceKind.DOCUMENT: frozenset({READ, WRITE, SHARE}),
    ResourceKind.CHANNEL: frozenset({READ, WRITE, SHARE}),
    ResourceKind.FACTORY: frozenset({CREATE}),
}


def channel_members(
    rows: Iterable[tuple[str, str, str]],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return the active members and the pending invitees of a channel.

    `rows` gives the holder, status, and cause of each read row in row order.
    """
    members: list[str] = []
    invited: list[str] = []
    for holder, status, cause in rows:
        if status == RowStatus.ACTIVE:
            members.append(holder)
        elif status == RowStatus.PENDING and cause == Cause.INVITE:
            invited.append(holder)
    return tuple(members), tuple(invited)


@dataclass(frozen=True, slots=True)
class AccessRow:
    """Hold one right of one participant on one resource.

    `parent_row` names the grantor's row that this row was derived from. A
    revocation also revokes every row whose parent chain reaches it.
    """

    row_id: int
    holder: ParticipantId
    resource_id: str
    right: str
    status: RowStatus
    grantor: ParticipantId | None
    parent_row: int | None
    round: int
    cause: Cause


class UnknownReference(ValueError):
    """Report a participant reference that names no participant or group."""


class ParticipantIndex:
    """Resolve IDs, names, and groups to participant IDs in declaration order."""

    def __init__(
        self,
        participants: Iterable[tuple[ParticipantId, str]],
        groups: Mapping[str, Iterable[str]],
    ) -> None:
        self.order: tuple[ParticipantId, ...] = ()
        order: list[ParticipantId] = []
        self._by_id: dict[str, ParticipantId] = {}
        self._by_name: dict[str, ParticipantId] = {}
        for participant_id, name in participants:
            if str(participant_id) in self._by_id:
                raise ValueError("Participant IDs must be unique")
            if name in self._by_name:
                raise ValueError(f"Participant names must be unique: {name}")
            self._by_id[str(participant_id)] = participant_id
            self._by_name[name] = participant_id
            order.append(participant_id)
        self.order = tuple(order)
        self._position = {participant: index for index, participant in enumerate(order)}
        self._groups: dict[str, tuple[ParticipantId, ...]] = {"all": self.order}
        for group, refs in groups.items():
            members: list[ParticipantId] = []
            for ref in refs:
                if ref.startswith("@"):
                    raise ValueError("A group cannot contain another group")
                members.append(self._one(ref))
            if len(set(members)) != len(members):
                raise ValueError(f"Group members must be unique: {group}")
            self._groups[group] = self.sort(members)
        # The references that name each participant: its ID and its groups.
        self._names: dict[ParticipantId, frozenset[str]] = {
            participant: frozenset({str(participant), "@all"}) for participant in order
        }
        for group, group_members in self._groups.items():
            if group != "all":
                for member in group_members:
                    self._names[member] |= {f"@{group}"}

    def _one(self, ref: str) -> ParticipantId:
        found = self._by_id.get(ref.lower()) or self._by_name.get(ref)
        if found is None:
            try:
                found = self._by_id.get(str(UUID(ref)))
            except ValueError:
                found = None
        if found is None:
            raise UnknownReference(f"Reference names no participant: {ref}")
        return found

    def resolve(self, refs: Iterable[str]) -> tuple[ParticipantId, ...]:
        """Return the unique participants that the references name, in order."""
        found: set[ParticipantId] = set()
        for ref in refs:
            if ref.startswith("@"):
                group = self._groups.get(ref[1:])
                if group is None:
                    raise UnknownReference(f"Reference names no group: {ref}")
                found.update(group)
            else:
                found.add(self._one(ref))
        return self.sort(found)

    def canonical(self, refs: Iterable[str]) -> tuple[str, ...]:
        """Return references in their stored form, each once.

        A group stays a group reference; a name or an ID becomes the ID.
        Groups come first, by name, then participants in declaration order.
        """
        groups: set[str] = set()
        participants: set[ParticipantId] = set()
        for ref in refs:
            if ref.startswith("@"):
                if ref[1:] not in self._groups:
                    raise UnknownReference(f"Reference names no group: {ref}")
                groups.add(ref)
            else:
                participants.add(self._one(ref))
        return (*sorted(groups), *(str(item) for item in self.sort(participants)))

    def ceiling(self, *maps: Mapping[str, Iterable[str]]) -> dict[str, tuple[str, ...]]:
        """Return the union of access maps, by right, in stored form.

        A ceiling keeps its group references, so its size does not grow
        with the number of participants that a group names.
        """
        rights: dict[str, list[str]] = {}
        for access in maps:
            for right, refs in access.items():
                rights.setdefault(right, []).extend(refs)
        return {
            right: self.canonical(refs)
            for right, refs in sorted(rights.items())
            if refs
        }

    def covers(self, refs: Iterable[str], participant: ParticipantId) -> bool:
        """Return whether stored references name the participant."""
        names = self._names.get(participant)
        return names is not None and not names.isdisjoint(refs)

    def names_other(self, refs: Iterable[str], participant: ParticipantId) -> bool:
        """Return whether stored references name a participant other than one."""
        for ref in refs:
            members = (
                self._groups[ref[1:]] if ref.startswith("@") else (self._one(ref),)
            )
            if any(member != participant for member in members[:2]):
                return True
        return False

    def sort(self, participants: Iterable[ParticipantId]) -> tuple[ParticipantId, ...]:
        return tuple(sorted(participants, key=self._position.__getitem__))

    def position(self, participant: ParticipantId) -> int:
        return self._position[participant]

    def __contains__(self, participant: object) -> bool:
        return participant in self._position


def expand(
    index: ParticipantIndex, access: Mapping[str, Iterable[str]]
) -> frozenset[tuple[ParticipantId, str]]:
    """Expand an access map to a set of (holder, right) pairs."""
    return frozenset(
        (holder, right)
        for right, refs in access.items()
        for holder in index.resolve(refs)
    )
