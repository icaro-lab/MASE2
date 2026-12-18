"""Define typed world effects. Effects are the only input that changes state."""

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from mase.encoding import JsonValue
from mase.schema_types import (
    ActivationId,
    Counter,
    ParticipantId,
    Payload,
    ResourceId,
    WireModel,
)
from mase.world.access import Cause, RowStatus
from mase.world.notices import validate_notice
from mase.world.resources import (
    Inviters,
    JoinMode,
    MessageForm,
    ResourceKind,
    WriteCheck,
)

type Pair = tuple[ResourceId, Counter]


class RecordChanged(WireModel):
    kind: Literal["record.changed"] = "record.changed"
    resource_id: ResourceId
    version: Counter
    value: Payload
    # Declared reads of a custom action: (record, version) at application time.
    reads: tuple[Pair, ...] = ()


class DocumentChanged(WireModel):
    """Record one change of a document's text as the change itself.

    `create` and `write` hold the whole new text. `append` holds the added
    text. `edit` holds the new passage, the replaced passage `old_text`, and
    its offset `at` in characters of the earlier text. `applied` rebuilds
    the text of the version.
    """

    kind: Literal["document.changed"] = "document.changed"
    resource_id: ResourceId
    version: Counter
    change: Literal["create", "write", "append", "edit"]
    text: str
    old_text: str | None = Field(default=None, exclude_if=lambda value: value is None)
    at: Counter | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def check_change(self) -> Self:
        if (self.change == "edit") != (
            self.old_text is not None and self.at is not None
        ):
            raise ValueError("Only an edit names the replaced text and its offset")
        return self

    def applied(self, previous: str) -> str:
        """Return the text after this change of `previous`."""
        if self.change in {"create", "write"}:
            return self.text
        if self.change == "append":
            return previous + self.text
        assert self.old_text is not None and self.at is not None
        end = self.at + len(self.old_text)
        if previous[self.at : end] != self.old_text:
            raise ValueError("The edit differs from the earlier text")
        return previous[: self.at] + self.text + previous[end:]


class MessageSent(WireModel):
    kind: Literal["message.sent"] = "message.sent"
    channel_id: ResourceId
    sender: ParticipantId
    body: Payload


class ChannelSettings(WireModel):
    """Hold channel rules. Member rights come from the channel ceiling."""

    join_mode: JoinMode = JoinMode.INVITE
    inviters: Inviters = Inviters.OWNER
    max_members: int | None = None
    history_for_newcomers: bool = False
    allow_leave: bool = True
    max_messages_per_round: int | None = None
    message_form: MessageForm = "text"
    body_schema: JsonValue | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    expires_round: Counter | None = None
    scope_id: ResourceId | None = None
    keep_rounds: Counter = Field(default=0, exclude_if=lambda value: value == 0)


class ResourceCreated(WireModel):
    kind: Literal["resource.created"] = "resource.created"
    resource_id: ResourceId
    resource_kind: ResourceKind
    name: str
    namespace: ParticipantId | None
    owner: ParticipantId | None
    factory_id: ResourceId | None
    write_check: WriteCheck = WriteCheck.VERSION
    media_type: str | None = None
    channel: ChannelSettings | None = None
    # The most rights the resource can give, by right: group references and
    # participant IDs, as `ParticipantIndex.ceiling` stores them.
    ceiling: dict[
        Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")],
        tuple[Annotated[str, Field(min_length=1, max_length=128)], ...],
    ] = Field(default_factory=dict)


class ResourceClosed(WireModel):
    kind: Literal["resource.closed"] = "resource.closed"
    resource_id: ResourceId
    reason: Literal["closed", "expired"]


class AccessChanged(WireModel):
    kind: Literal["access.changed"] = "access.changed"
    row_id: Counter
    holder: ParticipantId
    resource_id: ResourceId
    right: str
    from_status: RowStatus | None
    to_status: RowStatus
    grantor: ParticipantId | None = None
    parent_row: Counter | None = None
    cause: Cause


class NoticeIssued(WireModel):
    kind: Literal["notice"] = "notice"
    recipient: ParticipantId
    notice: str
    fields: Payload = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_fields(self) -> Self:
        if not isinstance(self.fields, dict):
            raise ValueError("Notice fields must be an object")
        validate_notice(self.notice, self.fields)
        return self


class WorkerRequested(WireModel):
    kind: Literal["worker.requested"] = "worker.requested"
    activation_id: ActivationId
    worker: ParticipantId
    factory_id: ResourceId
    parent: ParticipantId
    parent_activation_id: ActivationId | None
    effective_round: Counter
    expires_round: Counter
    documents: tuple[Pair, ...] = ()


class WorkerActivated(WireModel):
    kind: Literal["worker.activated"] = "worker.activated"
    activation_id: ActivationId
    worker: ParticipantId


class WorkerClosed(WireModel):
    kind: Literal["worker.closed"] = "worker.closed"
    activation_id: ActivationId
    worker: ParticipantId
    reason: Literal["expired", "revoked", "parent_closed"]


class ParticipantActive(WireModel):
    kind: Literal["participant.active"] = "participant.active"
    participant: ParticipantId
    active: bool


class ContextCleared(WireModel):
    """Drop earlier undelivered entries and start a new context this round."""

    kind: Literal["context.cleared"] = "context.cleared"
    participant: ParticipantId
    # True replaces the shown resources with `shown`.
    replace_shown: bool = False
    shown: tuple[ResourceId, ...] | None = None


class UsageCharged(WireModel):
    """Change shared counters. Live counts can fall; created counts only rise."""

    kind: Literal["usage.charged"] = "usage.charged"
    scope_id: ResourceId | None = None
    factory_id: ResourceId | None = None
    creator: ParticipantId | None = None
    counters: dict[str, int]


type Effect = Annotated[
    RecordChanged
    | DocumentChanged
    | MessageSent
    | ResourceCreated
    | ResourceClosed
    | AccessChanged
    | NoticeIssued
    | WorkerRequested
    | WorkerActivated
    | WorkerClosed
    | ParticipantActive
    | ContextCleared
    | UsageCharged,
    Field(discriminator="kind"),
]


class EffectList(WireModel):
    """Validate a logged effect list as one closed schema."""

    effects: tuple[Effect, ...]
