"""Declare resource kinds, names, document types, and resource specifications."""

import re
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, Field, model_validator

from mase.capacity import DEFAULT_CHANNEL_MEMBERS, MAX_PARTICIPANTS, MAX_ROUNDS
from mase.encoding import JsonValue
from mase.schema_types import (
    Choice,
    ContentDigest,
    ParticipantId,
    Payload,
    PolicyVersion,
    ResourceId,
    WireModel,
)
from mase.world.content_schema import mismatch, schema_errors


class ResourceKind(StrEnum):
    RECORD = "record"
    DOCUMENT = "document"
    CHANNEL = "channel"
    FACTORY = "factory"


class WriteCheck(StrEnum):
    """Select how a write names the version that it replaces."""

    VERSION = "version"
    NONE = "none"


class JoinMode(StrEnum):
    INVITE = "invite"
    OPEN = "open"
    REQUEST = "request"


class Inviters(StrEnum):
    OWNER = "owner"
    MEMBERS = "members"


# Documents hold text only. No code path executes a document.
DOCUMENT_TYPES: dict[str, str] = {
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".csv": "text/csv",
    ".json": "application/json",
    ".py": "text/x-python",
    ".js": "text/javascript",
    ".ts": "text/typescript",
    ".sql": "application/sql",
    ".html": "text/html",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
}
MEDIA_TYPES = frozenset(DOCUMENT_TYPES.values())

_NAME = re.compile(r"[^\x00-\x1f\x7f/]{1,128}")
_GROUP = re.compile(r"[a-z][a-z0-9_-]{0,63}")
BUILTIN_GROUPS = frozenset({"all"})


def resource_name(value: str) -> str:
    """Check a display name: 1 to 128 characters, no slash or control character."""
    if _NAME.fullmatch(value) is None or value != value.strip() or value[0] == "@":
        raise ValueError(
            "A name has 1 to 128 characters, no slash, no control character, "
            "no leading or trailing space, and does not start with @"
        )
    return value


def group_name(value: str) -> str:
    if _GROUP.fullmatch(value) is None or value in BUILTIN_GROUPS:
        raise ValueError("A group name uses a-z, 0-9, _ and -, and is not 'all'")
    return value


def media_type_for(name: str) -> str | None:
    """Return the media type that a file name suffix selects, or None."""
    for suffix, media_type in DOCUMENT_TYPES.items():
        if name.lower().endswith(suffix):
            return media_type
    return None


def document_text(value: str) -> str:
    """Check document text: valid Unicode with no NUL character."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("Document text must be valid Unicode") from exc
    if "\x00" in value:
        raise ValueError("Document text must not contain a NUL character")
    return value


type ResourceName = Annotated[str, AfterValidator(resource_name)]
# A reference is a participant ID, a participant name, "@<group>", or "@all".
type Ref = Annotated[str, Field(min_length=1, max_length=128)]
# Spec authors may write lists; tuples keep the stored spec immutable.
type Refs = Annotated[tuple[Ref, ...], Field(max_length=MAX_PARTICIPANTS, strict=False)]
# Keys are rights: read, write, share, create, or a custom action name.
type AccessMap = dict[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")], Refs]
type Lifetime = Annotated[int, Field(ge=1, le=MAX_ROUNDS - 1)]
type PerRound = Annotated[int, Field(ge=1, le=1_000_000)]
type Limit = Annotated[int, Field(ge=0, le=2**53 - 1)]
# What a channel's messages hold: plain text, a JSON object body, or either.
type MessageForm = Literal["text", "body", "any"]


def _media_type(value: str) -> str:
    if value not in MEDIA_TYPES:
        raise ValueError(f"Media type must be one of {sorted(MEDIA_TYPES)}")
    return value


type MediaType = Annotated[str, AfterValidator(_media_type)]


class RecordSpec(WireModel):
    """Declare a JSON record, its initial access rows, and its access ceiling."""

    record_id: ResourceId
    name: ResourceName | None = None
    value: Payload
    access: AccessMap = Field(default_factory=dict)
    ceiling: AccessMap | None = None
    write_check: Choice[WriteCheck] = WriteCheck.VERSION
    # The schema applies to every write. Empty initialization is opt-in.
    value_schema: JsonValue | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    empty_initial: bool = Field(default=False, exclude_if=lambda value: not value)
    # Rounds in which the record's one writer must write it. A model turn
    # that would end without a checked write sends its request again, within
    # `RunSettings.answer_retries`. Requires `view.check_calls`.
    due_rounds: Annotated[
        tuple[Annotated[int, Field(ge=0)], ...], Field(strict=False)
    ] = Field(default=(), exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def check_shape(self) -> Self:
        if list(self.due_rounds) != sorted(set(self.due_rounds)):
            raise ValueError("due_rounds must be increasing and unique")
        if self.empty_initial and (self.value is not None or self.value_schema is None):
            raise ValueError("empty_initial requires value=None and a write schema")
        if self.value_schema is not None:
            errors = schema_errors(self.value_schema)
            if errors:
                raise ValueError(f"value_schema is outside the subset: {errors[0]}")
            found = mismatch(self.value, self.value_schema)
            if found is not None and not self.empty_initial:
                raise ValueError(f"The initial value breaks value_schema: {found}")
        return self


class DocumentSpec(WireModel):
    """Declare an operator-provided text document.

    Use `document_from_file` to read text from a file at build time. The file's
    SHA-256 is kept in `source_digest`, so the log holds the complete input.
    """

    document_id: ResourceId
    name: ResourceName
    text: Annotated[str, AfterValidator(document_text)]
    media_type: MediaType
    access: AccessMap = Field(default_factory=dict)
    ceiling: AccessMap | None = None
    write_check: Choice[WriteCheck] = WriteCheck.VERSION
    source_digest: ContentDigest | None = None


class ChannelSpec(WireModel):
    """Declare a message channel. `read` is membership and `write` is send."""

    channel_id: ResourceId
    name: ResourceName | None = None
    access: AccessMap = Field(default_factory=dict)
    ceiling: AccessMap | None = None
    public: bool = False
    join_mode: Choice[JoinMode] = JoinMode.INVITE
    max_members: Annotated[int, Field(ge=1, le=MAX_PARTICIPANTS)] | None = None
    history_for_newcomers: bool = False
    allow_leave: bool = False
    max_messages_per_round: PerRound | None = None
    message_form: MessageForm = "text"
    # The shape of every message body; see `content_schema`.
    body_schema: JsonValue | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Rounds that a delivered message stays in each reader's update after the
    # round of its delivery, once it has left the reader's history window.
    keep_rounds: Annotated[int, Field(ge=0, le=MAX_ROUNDS)] = Field(
        default=0, exclude_if=lambda value: value == 0
    )

    @model_validator(mode="after")
    def check_body(self) -> Self:
        _check_body_schema(self.message_form, self.body_schema)
        return self


def _check_body_schema(form: str, schema: JsonValue | None) -> None:
    if schema is None:
        return
    if form == "text":
        raise ValueError("body_schema needs message_form 'body' or 'any'")
    errors = schema_errors(schema)
    if errors:
        raise ValueError(f"body_schema is outside the subset: {errors[0]}")


class ScopeSpec(WireModel):
    """Set shared counters for the factories that name this scope.

    A limit of None means no limit. Live counts rise on creation and fall on
    closure. Created counts only rise. Document bytes count the created
    documents as they are now.
    """

    scope_id: ResourceId
    max_created_documents: Limit | None = None
    max_document_bytes: Limit | None = None
    max_live_channels: Limit | None = None
    max_created_channels: Limit | None = None
    max_messages: Limit | None = None
    max_recipient_deliveries: Limit | None = None
    max_retained_message_bytes: Limit | None = None
    max_live_workers: Limit | None = None
    max_activations: Limit | None = None


class DocumentFactory(WireModel):
    """Let holders of `create` create text documents within limits."""

    kind: Literal["document"] = "document"
    factory_id: ResourceId
    name: ResourceName | None = None
    scope_id: ResourceId | None = None
    access: AccessMap = Field(default_factory=dict)
    allowed_types: Annotated[
        tuple[MediaType, ...], Field(min_length=1, strict=False)
    ] = (
        "text/plain",
        "text/markdown",
    )
    max_per_creator: Limit | None = None
    max_bytes: Annotated[int, Field(ge=1, le=16 * 1024 * 1024)] = 1_048_576
    # Rights that others can later receive on a created document, besides the
    # creator's read, write, and share.
    created_ceiling: AccessMap = Field(default_factory=dict)
    write_check: Choice[WriteCheck] = WriteCheck.VERSION


class ChannelFactory(WireModel):
    """Let holders of `create` create channels and invite permitted members."""

    kind: Literal["channel"] = "channel"
    factory_id: ResourceId
    name: ResourceName | None = None
    scope_id: ResourceId | None = None
    access: AccessMap = Field(default_factory=dict)
    allowed_members: Annotated[Refs, Field(min_length=1)]
    member_rights: Annotated[
        tuple[Literal["read", "write"], ...], Field(strict=False)
    ] = ("read", "write")
    join_mode: Choice[JoinMode] = JoinMode.INVITE
    inviters: Choice[Inviters] = Inviters.OWNER
    max_members: Annotated[int, Field(ge=1, le=MAX_PARTICIPANTS)] = (
        DEFAULT_CHANNEL_MEMBERS
    )
    max_lifetime_rounds: Lifetime | None = None
    history_for_newcomers: bool = False
    allow_leave: bool = True
    max_messages_per_round: PerRound | None = None
    message_form: MessageForm = "text"
    body_schema: JsonValue | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    max_per_creator: Limit | None = None
    # Rounds that a delivered message stays in each reader's update after the
    # round of its delivery, once it has left the reader's history window.
    keep_rounds: Annotated[int, Field(ge=0, le=MAX_ROUNDS)] = Field(
        default=0, exclude_if=lambda value: value == 0
    )

    @model_validator(mode="after")
    def check_rights(self) -> Self:
        if "read" not in self.member_rights:
            raise ValueError("Channel members always receive the read right")
        if len(set(self.member_rights)) != len(self.member_rights):
            raise ValueError("Member rights must be unique")
        _check_body_schema(self.message_form, self.body_schema)
        return self


class WorkerSlot(WireModel):
    """Bind a declared inactive participant to one fixed policy."""

    participant_id: ParticipantId
    policy_id: ResourceId
    policy_version: PolicyVersion
    policy_digest: ContentDigest


class WorkerFactory(WireModel):
    """Let holders of `create` activate predeclared worker participants."""

    kind: Literal["worker"] = "worker"
    factory_id: ResourceId
    name: ResourceName | None = None
    scope_id: ResourceId | None = None
    access: AccessMap = Field(default_factory=dict)
    slots: Annotated[tuple[WorkerSlot, ...], Field(min_length=1, strict=False)]
    allowed_documents: Annotated[
        tuple[ResourceId, ...], Field(max_length=16, strict=False)
    ] = ()
    max_lifetime_rounds: Lifetime

    @model_validator(mode="after")
    def check_unique(self) -> Self:
        if len({slot.participant_id for slot in self.slots}) != len(self.slots):
            raise ValueError("Worker slots must be unique")
        if len(set(self.allowed_documents)) != len(self.allowed_documents):
            raise ValueError("Inheritable documents must be unique")
        return self


type FactorySpec = Annotated[
    DocumentFactory | ChannelFactory | WorkerFactory, Field(discriminator="kind")
]
