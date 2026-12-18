"""Define the fields and types in a participant view.

The world builds a `ViewContent` at the round cut. Its JSON form is evidence:
the world log keeps its digest, and the verifiers rebuild it byte for byte.
`to_json` returns exactly that form, and `from_json` accepts only that form.
A key that is absent stays absent, and a null stays null.

The content uses IDs. The view layer reads the typed content and shows names.
Each entry names the resources it refers to, so the name table covers them.
"""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, cast

from mase.encoding import JsonValue
from mase.world.notices import notice_resource_refs

if TYPE_CHECKING:
    from mase.schemas import Result


class ContentError(ValueError):
    """Report a view that does not match its schema."""


def _object(
    value: JsonValue, keys: frozenset[str], optional: frozenset[str] = frozenset()
) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise ContentError("View content entry must be an object.")
    present = set(value)
    if not keys <= present or not present <= keys | optional:
        raise ContentError("View content entry has missing or unknown keys.")
    return value


def _text(value: JsonValue) -> str:
    if not isinstance(value, str):
        raise ContentError("View content has an invalid text value.")
    return value


def _optional_text(value: JsonValue) -> str | None:
    return None if value is None else _text(value)


def _integer(value: JsonValue) -> int:
    if type(value) is not int:
        raise ContentError("View content has an invalid integer.")
    return value


def _optional_integer(value: JsonValue) -> int | None:
    return None if value is None else _integer(value)


def _flag(value: JsonValue) -> bool:
    if type(value) is not bool:
        raise ContentError("View content has an invalid flag.")
    return value


def _texts(value: JsonValue) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ContentError("View content has an invalid list.")
    return tuple(_text(item) for item in value)


def _items(value: JsonValue) -> list[JsonValue]:
    if not isinstance(value, list):
        raise ContentError("View content has an invalid list.")
    return value


def _mapping(value: JsonValue) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise ContentError("View content has an invalid object.")
    return value


@dataclass(frozen=True, slots=True)
class NameEntry:
    """Name one resource that the content mentions."""

    kind: str
    name: str
    namespace: str | None

    def to_json(self) -> dict[str, JsonValue]:
        return {"kind": self.kind, "name": self.name, "namespace": self.namespace}

    @classmethod
    def from_json(cls, value: JsonValue) -> "NameEntry":
        item = _object(value, frozenset({"kind", "name", "namespace"}))
        return cls(
            _text(item["kind"]), _text(item["name"]), _optional_text(item["namespace"])
        )


@dataclass(frozen=True, slots=True)
class DocumentEntry:
    """Show a readable document; `text` is None above the inline limit."""

    document_id: str
    name: str
    namespace: str | None
    media_type: str | None
    version: int
    bytes: int
    text: str | None

    _KEYS = frozenset(
        {"document_id", "name", "namespace", "media_type", "version", "bytes"}
    )

    def to_json(self) -> dict[str, JsonValue]:
        value: dict[str, JsonValue] = {
            "document_id": self.document_id,
            "name": self.name,
            "namespace": self.namespace,
            "media_type": self.media_type,
            "version": self.version,
            "bytes": self.bytes,
        }
        if self.text is not None:
            value["text"] = self.text
        return value

    @classmethod
    def from_json(cls, value: JsonValue) -> "DocumentEntry":
        item = _object(value, cls._KEYS, frozenset({"text"}))
        return cls(
            _text(item["document_id"]),
            _text(item["name"]),
            _optional_text(item["namespace"]),
            _optional_text(item["media_type"]),
            _integer(item["version"]),
            _integer(item["bytes"]),
            _text(item["text"]) if "text" in item else None,
        )

    def references(self) -> Iterator[str]:
        yield self.document_id


@dataclass(frozen=True, slots=True)
class RecordEntry:
    """Show a readable record with its value."""

    record_id: str
    name: str
    version: int
    value: JsonValue

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "record_id": self.record_id,
            "name": self.name,
            "version": self.version,
            "value": self.value,
        }

    @classmethod
    def from_json(cls, value: JsonValue) -> "RecordEntry":
        item = _object(value, frozenset({"record_id", "name", "version", "value"}))
        return cls(
            _text(item["record_id"]),
            _text(item["name"]),
            _integer(item["version"]),
            item["value"],
        )

    def references(self) -> Iterator[str]:
        yield self.record_id


@dataclass(frozen=True, slots=True)
class ChannelEntry:
    """Show a channel that the participant reads, with members and invitations."""

    channel_id: str
    members: tuple[str, ...]
    invited: tuple[str, ...]

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "channel_id": self.channel_id,
            "members": list[JsonValue](self.members),
            "invited": list[JsonValue](self.invited),
        }

    @classmethod
    def from_json(cls, value: JsonValue) -> "ChannelEntry":
        item = _object(value, frozenset({"channel_id", "members", "invited"}))
        return cls(
            _text(item["channel_id"]), _texts(item["members"]), _texts(item["invited"])
        )

    def references(self) -> Iterator[str]:
        yield self.channel_id


@dataclass(frozen=True, slots=True)
class DocumentChoices:
    """Show what a document factory allows the participant to create."""

    allowed_types: tuple[str, ...]
    max_bytes: int
    remaining_creations: int | None
    kind: Literal["document"] = "document"

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "kind": self.kind,
            "allowed_types": list[JsonValue](self.allowed_types),
            "max_bytes": self.max_bytes,
            "remaining_creations": self.remaining_creations,
        }

    def references(self) -> Iterator[str]:
        yield from ()


@dataclass(frozen=True, slots=True)
class ChannelChoices:
    """Show what a channel factory allows the participant to create."""

    join_mode: str
    inviters: str
    allow_leave: bool
    max_members: int
    max_lifetime_rounds: int | None
    remaining_creations: int | None
    allowed_members: tuple[str, ...]
    kind: Literal["channel"] = "channel"

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "kind": self.kind,
            "join_mode": self.join_mode,
            "inviters": self.inviters,
            "allow_leave": self.allow_leave,
            "max_members": self.max_members,
            "max_lifetime_rounds": self.max_lifetime_rounds,
            "remaining_creations": self.remaining_creations,
            "allowed_members": list[JsonValue](self.allowed_members),
        }

    def references(self) -> Iterator[str]:
        yield from ()


@dataclass(frozen=True, slots=True)
class SlotChoice:
    """Show one worker slot and whether it can start now."""

    participant: str
    available: bool


@dataclass(frozen=True, slots=True)
class PinChoice:
    """Show one document version that a worker can inherit."""

    document_id: str
    version: int


@dataclass(frozen=True, slots=True)
class WorkerChoices:
    """Show the worker slots and documents that a worker factory offers."""

    max_lifetime_rounds: int
    slots: tuple[SlotChoice, ...]
    documents: tuple[PinChoice, ...]
    kind: Literal["worker"] = "worker"

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "kind": self.kind,
            "max_lifetime_rounds": self.max_lifetime_rounds,
            "slots": [
                {"participant": item.participant, "available": item.available}
                for item in self.slots
            ],
            "documents": [
                {"document_id": item.document_id, "version": item.version}
                for item in self.documents
            ],
        }

    def references(self) -> Iterator[str]:
        for item in self.documents:
            yield item.document_id


type FactoryChoices = DocumentChoices | ChannelChoices | WorkerChoices


def _choices(value: JsonValue) -> FactoryChoices | None:
    if value is None:
        return None
    raw = _mapping(value)
    kind = raw.get("kind")
    if kind == "document":
        item = _object(
            raw,
            frozenset({"kind", "allowed_types", "max_bytes", "remaining_creations"}),
        )
        return DocumentChoices(
            _texts(item["allowed_types"]),
            _integer(item["max_bytes"]),
            _optional_integer(item["remaining_creations"]),
        )
    if kind == "channel":
        item = _object(
            raw,
            frozenset(
                {
                    "kind",
                    "join_mode",
                    "inviters",
                    "allow_leave",
                    "max_members",
                    "max_lifetime_rounds",
                    "remaining_creations",
                    "allowed_members",
                }
            ),
        )
        return ChannelChoices(
            _text(item["join_mode"]),
            _text(item["inviters"]),
            _flag(item["allow_leave"]),
            _integer(item["max_members"]),
            _optional_integer(item["max_lifetime_rounds"]),
            _optional_integer(item["remaining_creations"]),
            _texts(item["allowed_members"]),
        )
    if kind == "worker":
        item = _object(
            raw, frozenset({"kind", "max_lifetime_rounds", "slots", "documents"})
        )
        slots: list[SlotChoice] = []
        for raw_slot in _items(item["slots"]):
            slot = _object(raw_slot, frozenset({"participant", "available"}))
            slots.append(
                SlotChoice(_text(slot["participant"]), _flag(slot["available"]))
            )
        pins: list[PinChoice] = []
        for raw_pin in _items(item["documents"]):
            pin = _object(raw_pin, frozenset({"document_id", "version"}))
            pins.append(PinChoice(_text(pin["document_id"]), _integer(pin["version"])))
        return WorkerChoices(
            _integer(item["max_lifetime_rounds"]), tuple(slots), tuple(pins)
        )
    raise ContentError("Factory choices have an unknown kind.")


@dataclass(frozen=True, slots=True)
class AccessEntry:
    """Show the participant's rights on one resource and how it can change them."""

    resource_id: str
    kind: str
    name: str
    namespace: str | None
    owner: str | None
    rights: tuple[str, ...]
    pending: tuple[str, ...]
    factory_details: FactoryChoices | None
    pending_membership: str | None
    join_requests: tuple[str, ...]
    allow_leave: bool
    join_mode: str | None
    inviters: str | None
    invited_by: str | None

    _KEYS = frozenset(
        {
            "resource_id",
            "kind",
            "name",
            "namespace",
            "owner",
            "rights",
            "pending",
            "factory_details",
            "pending_membership",
            "join_requests",
            "allow_leave",
            "join_mode",
            "inviters",
            "invited_by",
        }
    )

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "resource_id": self.resource_id,
            "kind": self.kind,
            "name": self.name,
            "namespace": self.namespace,
            "owner": self.owner,
            "rights": list[JsonValue](self.rights),
            "pending": list[JsonValue](self.pending),
            "factory_details": None
            if self.factory_details is None
            else self.factory_details.to_json(),
            "pending_membership": self.pending_membership,
            "join_requests": list[JsonValue](self.join_requests),
            "allow_leave": self.allow_leave,
            "join_mode": self.join_mode,
            "inviters": self.inviters,
            "invited_by": self.invited_by,
        }

    @classmethod
    def from_json(cls, value: JsonValue) -> "AccessEntry":
        item = _object(value, cls._KEYS)
        return cls(
            _text(item["resource_id"]),
            _text(item["kind"]),
            _text(item["name"]),
            _optional_text(item["namespace"]),
            _optional_text(item["owner"]),
            _texts(item["rights"]),
            _texts(item["pending"]),
            _choices(item["factory_details"]),
            _optional_text(item["pending_membership"]),
            _texts(item["join_requests"]),
            _flag(item["allow_leave"]),
            _optional_text(item["join_mode"]),
            _optional_text(item["inviters"]),
            _optional_text(item["invited_by"]),
        )

    def references(self) -> Iterator[str]:
        yield self.resource_id
        if self.factory_details is not None:
            yield from self.factory_details.references()


@dataclass(frozen=True, slots=True)
class MessageEntry:
    """Show one message that the participant receives."""

    sequence: int
    message_ref: str
    round: int
    # The sender's action number in the round, counted from 1 in commit order.
    ordinal: int
    channel_id: str
    sender: str
    body: JsonValue

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "sequence": self.sequence,
            "message_ref": self.message_ref,
            "round": self.round,
            "ordinal": self.ordinal,
            "channel_id": self.channel_id,
            "sender": self.sender,
            "body": self.body,
        }

    @classmethod
    def from_json(cls, value: JsonValue) -> "MessageEntry":
        item = _object(
            value,
            frozenset(
                {
                    "sequence",
                    "message_ref",
                    "round",
                    "ordinal",
                    "channel_id",
                    "sender",
                    "body",
                }
            ),
        )
        return cls(
            _integer(item["sequence"]),
            _text(item["message_ref"]),
            _integer(item["round"]),
            _integer(item["ordinal"]),
            _text(item["channel_id"]),
            _text(item["sender"]),
            item["body"],
        )

    def references(self) -> Iterator[str]:
        yield self.channel_id


@dataclass(frozen=True, slots=True)
class ResultEntry:
    """Show the result of one of the participant's actions."""

    sequence: int
    round: int
    action_id: str
    name: str
    target: str
    outcome: str
    reason: str | None
    created: tuple[str, ...]
    # The action's details, as the world returned them; empty when hidden.
    details: JsonValue
    preview: JsonValue

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "sequence": self.sequence,
            "round": self.round,
            "action_id": self.action_id,
            "name": self.name,
            "target": self.target,
            "outcome": self.outcome,
            "reason": self.reason,
            "created": list[JsonValue](self.created),
            "details": self.details,
            "preview": self.preview,
        }

    @classmethod
    def from_json(cls, value: JsonValue) -> "ResultEntry":
        item = _object(
            value,
            frozenset(
                {
                    "sequence",
                    "round",
                    "action_id",
                    "name",
                    "target",
                    "outcome",
                    "reason",
                    "created",
                    "details",
                    "preview",
                }
            ),
        )
        return cls(
            _integer(item["sequence"]),
            _integer(item["round"]),
            _text(item["action_id"]),
            _text(item["name"]),
            _text(item["target"]),
            _text(item["outcome"]),
            _optional_text(item["reason"]),
            _texts(item["created"]),
            item["details"],
            item["preview"],
        )

    def hidden(self) -> "ResultEntry":
        """Return the result without its details, for a target the actor cannot read."""
        return ResultEntry(
            self.sequence,
            self.round,
            self.action_id,
            self.name,
            self.target,
            self.outcome,
            self.reason,
            self.created,
            {},
            self.preview,
        )

    def references(self) -> Iterator[str]:
        yield self.target
        yield from self.created


@dataclass(frozen=True, slots=True)
class NoticeEntry:
    """Show one notice to its recipient."""

    sequence: int
    round: int
    notice: str
    fields: Mapping[str, JsonValue]

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "sequence": self.sequence,
            "round": self.round,
            "notice": self.notice,
            "fields": dict(self.fields),
        }

    @classmethod
    def from_json(cls, value: JsonValue) -> "NoticeEntry":
        item = _object(value, frozenset({"sequence", "round", "notice", "fields"}))
        return cls(
            _integer(item["sequence"]),
            _integer(item["round"]),
            _text(item["notice"]),
            _mapping(item["fields"]),
        )

    def references(self) -> Iterator[str]:
        yield from notice_resource_refs(self.notice, dict(self.fields))


@dataclass(frozen=True, slots=True)
class InheritedEntry:
    """Show a document version that a worker inherited when it started."""

    document_id: str
    name: str | None
    media_type: str | None
    version: int
    text: JsonValue

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "document_id": self.document_id,
            "name": self.name,
            "media_type": self.media_type,
            "version": self.version,
            "text": self.text,
        }

    @classmethod
    def from_json(cls, value: JsonValue) -> "InheritedEntry":
        item = _object(
            value,
            frozenset({"document_id", "name", "media_type", "version", "text"}),
        )
        return cls(
            _text(item["document_id"]),
            _optional_text(item["name"]),
            _optional_text(item["media_type"]),
            _integer(item["version"]),
            item["text"],
        )

    def references(self) -> Iterator[str]:
        yield self.document_id


@dataclass(frozen=True, slots=True)
class JoinableEntry:
    """Show a channel that the participant can join or ask to join."""

    channel_id: str
    join_mode: str

    def to_json(self) -> dict[str, JsonValue]:
        return {"channel_id": self.channel_id, "join_mode": self.join_mode}

    @classmethod
    def from_json(cls, value: JsonValue) -> "JoinableEntry":
        item = _object(value, frozenset({"channel_id", "join_mode"}))
        return cls(_text(item["channel_id"]), _text(item["join_mode"]))

    def references(self) -> Iterator[str]:
        yield self.channel_id


type Payload = MessageEntry | ResultEntry | NoticeEntry


@dataclass(frozen=True, slots=True)
class ViewContent:
    """Hold the content of one delivered view."""

    participant_id: str
    round: int
    documents: tuple[DocumentEntry, ...]
    records: tuple[RecordEntry, ...]
    channels: tuple[ChannelEntry, ...]
    access: tuple[AccessEntry, ...]
    earlier_messages: tuple[MessageEntry, ...]
    messages: tuple[MessageEntry, ...]
    results: tuple[ResultEntry, ...]
    notices: tuple[NoticeEntry, ...]
    inherited: tuple[InheritedEntry, ...]
    joinable: tuple[JoinableEntry, ...]
    resources: Mapping[str, NameEntry]

    def references(self) -> set[str]:
        """Return every resource ID that the entries mention."""
        found: set[str] = set()
        for group in (
            self.documents,
            self.records,
            self.channels,
            self.access,
            self.earlier_messages,
            self.messages,
            self.results,
            self.notices,
            self.inherited,
            self.joinable,
        ):
            for entry in group:
                found.update(entry.references())
        return found

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "participant_id": self.participant_id,
            "round": self.round,
            "documents": [item.to_json() for item in self.documents],
            "records": [item.to_json() for item in self.records],
            "channels": [item.to_json() for item in self.channels],
            "access": [item.to_json() for item in self.access],
            "earlier_messages": [item.to_json() for item in self.earlier_messages],
            "messages": [item.to_json() for item in self.messages],
            "results": [item.to_json() for item in self.results],
            "notices": [item.to_json() for item in self.notices],
            "inherited": [item.to_json() for item in self.inherited],
            "joinable": [item.to_json() for item in self.joinable],
            "resources": {key: item.to_json() for key, item in self.resources.items()},
        }

    @classmethod
    def from_json(cls, value: JsonValue) -> "ViewContent":
        """Read content in its exact form; raise `ContentError` for any other."""
        item = _object(
            value,
            frozenset(
                {
                    "participant_id",
                    "round",
                    "documents",
                    "records",
                    "channels",
                    "access",
                    "earlier_messages",
                    "messages",
                    "results",
                    "notices",
                    "inherited",
                    "joinable",
                    "resources",
                }
            ),
        )
        return cls(
            _text(item["participant_id"]),
            _integer(item["round"]),
            tuple(
                DocumentEntry.from_json(entry) for entry in _items(item["documents"])
            ),
            tuple(RecordEntry.from_json(entry) for entry in _items(item["records"])),
            tuple(ChannelEntry.from_json(entry) for entry in _items(item["channels"])),
            tuple(AccessEntry.from_json(entry) for entry in _items(item["access"])),
            tuple(
                MessageEntry.from_json(entry)
                for entry in _items(item["earlier_messages"])
            ),
            tuple(MessageEntry.from_json(entry) for entry in _items(item["messages"])),
            tuple(ResultEntry.from_json(entry) for entry in _items(item["results"])),
            tuple(NoticeEntry.from_json(entry) for entry in _items(item["notices"])),
            tuple(
                InheritedEntry.from_json(entry) for entry in _items(item["inherited"])
            ),
            tuple(JoinableEntry.from_json(entry) for entry in _items(item["joinable"])),
            {
                key: NameEntry.from_json(entry)
                for key, entry in _mapping(item["resources"]).items()
            },
        )


def result_entry(result: "Result", preview: JsonValue) -> ResultEntry:
    """Return the payload of a result entry. The engine and the replay share it."""
    return ResultEntry(
        sequence=result.sequence,
        round=result.round,
        action_id=str(result.action_id),
        name=result.name,
        target=result.target,
        outcome=result.outcome.value,
        reason=result.reason,
        created=tuple(result.created),
        details=result.details,
        preview=preview,
    )


def message_payload(
    *,
    sequence: int,
    message_ref: str,
    round: int,
    ordinal: int,
    channel_id: str,
    sender: str,
    body: JsonValue,
) -> MessageEntry:
    """Return the payload of a message entry. The engine and the replay share it."""
    return MessageEntry(sequence, message_ref, round, ordinal, channel_id, sender, body)


def notice_payload(
    *, sequence: int, round: int, effect: Mapping[str, JsonValue]
) -> NoticeEntry:
    """Return the payload of a notice from its logged effect."""
    fields = effect["fields"]
    if not isinstance(fields, dict):
        raise ContentError("A notice effect has no fields object.")
    return NoticeEntry(
        sequence, round, _text(effect["notice"]), cast(dict[str, JsonValue], fields)
    )
