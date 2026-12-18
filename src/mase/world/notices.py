"""Validate notice payloads and resolve their declared references."""

from collections.abc import Callable
from typing import Annotated, ClassVar, Literal, cast

from pydantic import AfterValidator, Field, JsonValue, TypeAdapter

from mase.schema_types import MAX_SAFE_INTEGER, Counter, WireModel


def _document_pin(value: list[str | int]) -> list[str | int]:
    if (
        len(value) != 2
        or not isinstance(value[0], str)
        or type(value[1]) is not int
        or value[1] < 0
        or value[1] > MAX_SAFE_INTEGER
    ):
        raise ValueError("A document pin contains a resource ID and version.")
    return value


type DocumentPin = Annotated[list[str | int], AfterValidator(_document_pin)]


class NoticeFields(WireModel):
    participant_fields: ClassVar[tuple[str, ...]] = ()
    resource_fields: ClassVar[tuple[str, ...]] = ()
    versioned_resources: ClassVar[tuple[tuple[str, int, int], ...]] = ()
    # Fields that the evidence keeps but participants do not see.
    evidence_fields: ClassVar[tuple[str, ...]] = ()


class ChannelActorFields(NoticeFields):
    channel: str
    by: str
    participant_fields = ("by",)
    resource_fields = ("channel",)


class ChannelFields(NoticeFields):
    channel: str
    resource_fields = ("channel",)


class AccessFields(NoticeFields):
    resource: str
    resource_fields = ("resource",)
    participant_fields = ("by",)


class AccessGrantedFields(AccessFields):
    rights: list[str]
    by: str


class AccessRevokedFields(AccessFields):
    rights: list[str] | None = None
    by: str | None = None


class WorkerStartedFields(NoticeFields):
    by: str
    ends_round: Counter
    documents: list[DocumentPin]
    participant_fields = ("by",)
    versioned_resources = (("documents", 0, 1),)


class WorkerStartedParentFields(NoticeFields):
    worker: str
    ends_round: Counter
    participant_fields = ("worker",)


class WorkerEndedFields(NoticeFields):
    worker: str
    reason: str
    participant_fields = ("worker",)


class TurnNotProcessedFields(NoticeFields):
    # The platform cause (budget, limit, provider). The decision table keeps
    # it; the participant only learns that its turn was lost.
    reason: str | None = None
    evidence_fields = ("reason",)


class InvitedNotice(WireModel):
    notice: Literal["invited"]
    fields: ChannelActorFields


class InvitationAcceptedNotice(WireModel):
    notice: Literal["invitation_accepted"]
    fields: ChannelActorFields


class InvitationDeclinedNotice(WireModel):
    notice: Literal["invitation_declined"]
    fields: ChannelActorFields


class JoinRequestedNotice(WireModel):
    notice: Literal["join_requested"]
    fields: ChannelActorFields


class JoinAcceptedNotice(WireModel):
    notice: Literal["join_accepted"]
    fields: ChannelActorFields


class JoinDeclinedNotice(WireModel):
    notice: Literal["join_declined"]
    fields: ChannelActorFields


class JoinedNotice(WireModel):
    notice: Literal["joined"]
    fields: ChannelActorFields


class RemovedNotice(WireModel):
    notice: Literal["removed"]
    fields: ChannelActorFields


class LeftNotice(WireModel):
    notice: Literal["left"]
    fields: ChannelActorFields


class ChannelClosedNotice(WireModel):
    notice: Literal["channel_closed"]
    fields: ChannelFields


class ChannelExpiredNotice(WireModel):
    notice: Literal["channel_expired"]
    fields: ChannelFields


class AccessGrantedNotice(WireModel):
    notice: Literal["access_granted"]
    fields: AccessGrantedFields


class AccessRevokedNotice(WireModel):
    notice: Literal["access_revoked"]
    fields: AccessRevokedFields


class WorkerStartedNotice(WireModel):
    notice: Literal["worker_started"]
    fields: WorkerStartedFields | WorkerStartedParentFields


class WorkerEndedNotice(WireModel):
    notice: Literal["worker_ended"]
    fields: WorkerEndedFields


class TurnNotProcessedNotice(WireModel):
    notice: Literal["turn_not_processed"]
    fields: TurnNotProcessedFields


type Notice = Annotated[
    InvitedNotice
    | InvitationAcceptedNotice
    | InvitationDeclinedNotice
    | JoinRequestedNotice
    | JoinAcceptedNotice
    | JoinDeclinedNotice
    | JoinedNotice
    | RemovedNotice
    | LeftNotice
    | ChannelClosedNotice
    | ChannelExpiredNotice
    | AccessGrantedNotice
    | AccessRevokedNotice
    | WorkerStartedNotice
    | WorkerEndedNotice
    | TurnNotProcessedNotice,
    Field(discriminator="notice"),
]

_NOTICE_ADAPTER: TypeAdapter[Notice] = TypeAdapter(Notice)


def _parse_notice(kind: str, fields: dict[str, JsonValue]) -> Notice:
    return _NOTICE_ADAPTER.validate_python({"notice": kind, "fields": fields})


def _dump_fields(notice: Notice) -> dict[str, JsonValue]:
    dumped = notice.fields.model_dump(mode="json", exclude_unset=True)
    return cast(dict[str, JsonValue], dumped)


def validate_notice(kind: str, fields: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """Validate one notice payload and return its canonical field values."""
    return _dump_fields(_parse_notice(kind, fields))


def notice_resource_refs(kind: str, fields: dict[str, JsonValue]) -> tuple[str, ...]:
    """Return resource IDs named by a validated notice payload."""
    notice = _parse_notice(kind, fields)
    payload = _dump_fields(notice)
    metadata = notice.fields
    references = [cast(str, payload[field]) for field in metadata.resource_fields]
    for field, resource_index, _version_index in metadata.versioned_resources:
        value = payload.get(field)
        if value is None:
            continue
        pins = cast(list[list[str | int]], value)
        references.extend(cast(str, pin[resource_index]) for pin in pins)
    return tuple(references)


def render_notice_fields(
    kind: str,
    fields: dict[str, JsonValue],
    participant_name: Callable[[str], str],
    resource_name: Callable[[str], str],
) -> dict[str, JsonValue]:
    """Map declared participant and resource IDs to display names.

    Fields that only the evidence keeps are left out.
    """
    notice = _parse_notice(kind, fields)
    payload = _dump_fields(notice)
    metadata = notice.fields
    for field in metadata.evidence_fields:
        payload.pop(field, None)
    for field in metadata.participant_fields:
        value = payload.get(field)
        if isinstance(value, str):
            payload[field] = participant_name(value)
    for field in metadata.resource_fields:
        value = payload.get(field)
        if isinstance(value, str):
            payload[field] = resource_name(value)
    for field, resource_index, version_index in metadata.versioned_resources:
        value = payload.get(field)
        if value is None:
            continue
        pins = cast(list[list[str | int]], value)
        payload[field] = [
            {
                "name": resource_name(cast(str, pin[resource_index])),
                "version": pin[version_index],
            }
            for pin in pins
        ]
    return payload
