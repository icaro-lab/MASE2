"""Register built-in actions and describe custom actions supplied by projects.

The registry is the single source for argument validation, required rights,
tool definitions, and the documentation action table.
"""

import hashlib
import inspect
import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Self, cast

from pydantic import AfterValidator, BaseModel, Field, model_validator

from mase.capacity import MAX_PARTICIPANTS, MAX_ROUNDS
from mase.encoding import DEFAULT_MAX_BYTES, InvalidJSON, JsonValue, canonical_bytes
from mase.schema_types import (
    Counter,
    ExecutionId,
    ParticipantId,
    Payload,
    ResourceId,
    WireModel,
)
from mase.world.resources import (
    MediaType,
    ResourceKind,
    ResourceName,
    document_text,
)

if TYPE_CHECKING:
    pass


type Text = Annotated[str, AfterValidator(document_text)]
type Rights = Annotated[
    tuple[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")], ...],
    Field(min_length=1, max_length=16),
]


class NoArguments(WireModel):
    pass


class SetRecordArguments(WireModel):
    value: Payload


class CreateDocumentArguments(WireModel):
    name: ResourceName
    text: Text
    # None selects the media type from the name suffix.
    media_type: MediaType | None = None


class WriteDocumentArguments(WireModel):
    text: Text


class AppendDocumentArguments(WireModel):
    text: Annotated[Text, Field(min_length=1)]


class EditDocumentArguments(WireModel):
    old_text: Annotated[Text, Field(min_length=1)]
    new_text: Text


class SendMessageArguments(WireModel):
    """Hold a message: plain text, or a structured body with named fields."""

    text: str | None = None
    body: Payload = None

    @model_validator(mode="after")
    def check_one(self) -> Self:
        if (self.text is None) == (self.body is None):
            raise ValueError("Give exactly one of text and body")
        if self.body is not None and not isinstance(self.body, dict):
            raise ValueError("A message body is a JSON object")
        return self


class CreateChannelArguments(WireModel):
    name: ResourceName
    invite: Annotated[
        tuple[ParticipantId, ...], Field(max_length=MAX_PARTICIPANTS)
    ] = ()
    lifetime_rounds: Annotated[int, Field(ge=1, le=MAX_ROUNDS - 1)] | None = None

    @model_validator(mode="after")
    def check_unique(self) -> Self:
        if len(set(self.invite)) != len(self.invite):
            raise ValueError("Invited participants must be unique")
        return self


class ParticipantArguments(WireModel):
    participant: ParticipantId


class RespondInvitationArguments(WireModel):
    accept: bool
    # Set by an owner or share holder who answers a join request.
    participant: ParticipantId | None = None


class AccessArguments(WireModel):
    participant: ParticipantId
    rights: Rights

    @model_validator(mode="after")
    def check_unique(self) -> Self:
        if len(set(self.rights)) != len(self.rights):
            raise ValueError("Rights must be unique")
        return self


class DocumentPin(WireModel):
    document_id: ResourceId
    version: Counter


class ActivateWorkerArguments(WireModel):
    worker: ParticipantId
    lifetime_rounds: Annotated[int, Field(ge=1, le=MAX_ROUNDS - 1)]
    documents: Annotated[tuple[DocumentPin, ...], Field(max_length=16)] = ()

    @model_validator(mode="after")
    def check_unique(self) -> Self:
        if len({item.document_id for item in self.documents}) != len(self.documents):
            raise ValueError("Each inherited document selects one version")
        return self


@dataclass(frozen=True, slots=True)
class ActionDefinition:
    """Describe one built-in action for validation, tools, and documentation."""

    name: str
    arguments: type[WireModel]
    target: ResourceKind
    # For factory targets, the factory kind that the action requires.
    factory_kind: str | None
    right: str
    description: str
    versioned: bool = False
    # Membership actions use conditions beyond the ordinary resource right.
    authority: str | None = None


BUILTIN_ACTIONS: tuple[ActionDefinition, ...] = (
    ActionDefinition(
        "set_record",
        SetRecordArguments,
        ResourceKind.RECORD,
        None,
        "write",
        "Replace the value of a record.",
        versioned=True,
    ),
    ActionDefinition(
        "create_document",
        CreateDocumentArguments,
        ResourceKind.FACTORY,
        "document",
        "create",
        "Create a new text document. You become its owner.",
    ),
    ActionDefinition(
        "write_document",
        WriteDocumentArguments,
        ResourceKind.DOCUMENT,
        None,
        "write",
        "Replace the full text of a document.",
        versioned=True,
    ),
    ActionDefinition(
        "append_document",
        AppendDocumentArguments,
        ResourceKind.DOCUMENT,
        None,
        "write",
        "Add text to the end of a document.",
        versioned=True,
    ),
    ActionDefinition(
        "edit_document",
        EditDocumentArguments,
        ResourceKind.DOCUMENT,
        None,
        "write",
        "Replace one exact passage of a document. The old text must occur once.",
        versioned=True,
    ),
    ActionDefinition(
        "send_message",
        SendMessageArguments,
        ResourceKind.CHANNEL,
        None,
        "write",
        "Send a message to a channel. Members receive it in the next round.",
    ),
    ActionDefinition(
        "create_channel",
        CreateChannelArguments,
        ResourceKind.FACTORY,
        "channel",
        "create",
        "Create a channel and invite participants. You become its owner.",
    ),
    ActionDefinition(
        "invite",
        ParticipantArguments,
        ResourceKind.CHANNEL,
        None,
        "share",
        "Invite a participant to a channel.",
        authority='A participant with `share`. When `inviters="members"`, any member.',
    ),
    ActionDefinition(
        "respond_invitation",
        RespondInvitationArguments,
        ResourceKind.CHANNEL,
        None,
        "read",
        "Accept or decline an invitation. Owners and holders of share can answer join requests.",
        authority="The invited participant. For a join request: the owner or a participant with `share`.",
    ),
    ActionDefinition(
        "join_channel",
        NoArguments,
        ResourceKind.CHANNEL,
        None,
        "read",
        "Join an open channel, or ask to join a channel that takes requests.",
        authority="A participant on the `read` ceiling, if the channel is open or takes requests",
    ),
    ActionDefinition(
        "leave_channel",
        NoArguments,
        ResourceKind.CHANNEL,
        None,
        "read",
        "Leave a channel. You stop receiving its messages and lose your rights "
        "on it. You can join again only if the channel is open or takes requests.",
        authority="A member",
    ),
    ActionDefinition(
        "remove_member",
        ParticipantArguments,
        ResourceKind.CHANNEL,
        None,
        "share",
        "Remove a member from a channel. The member stops receiving its messages "
        "and loses its rights on it.",
        authority="The owner, or a participant with `share`",
    ),
    ActionDefinition(
        "close_channel",
        NoArguments,
        ResourceKind.CHANNEL,
        None,
        "owner",
        "Close a channel that you own. All members lose access, and messages "
        "not yet delivered are withheld.",
        authority="The owner",
    ),
    ActionDefinition(
        "share",
        AccessArguments,
        ResourceKind.RECORD,
        None,
        "share",
        "Give another participant rights that you hold on a {resource}.",
    ),
    ActionDefinition(
        "revoke",
        AccessArguments,
        ResourceKind.RECORD,
        None,
        "share",
        "Take back rights that you gave, or any rights on a {resource} you own. "
        "Rights that were passed on from them are also taken back.",
        authority="The owner, or the participant who gave the right",
    ),
    ActionDefinition(
        "activate_worker",
        ActivateWorkerArguments,
        ResourceKind.FACTORY,
        "worker",
        "create",
        "Start a worker participant. It starts in the next round.",
    ),
)
BUILTIN = {definition.name: definition for definition in BUILTIN_ACTIONS}
# Reads are answered inside a turn. They are not actions.
READ_TOOLS = frozenset({"read_document", "read_record"})
RESERVED_NAMES = frozenset(BUILTIN) | READ_TOOLS
# `share` and `revoke` accept records, documents, and channels.
ACCESS_TARGETS = frozenset(
    {ResourceKind.RECORD, ResourceKind.DOCUMENT, ResourceKind.CHANNEL}
)


MAX_REJECTION_MESSAGE = 200


class ActionRejected(ValueError):
    """Report an expected refusal from custom action code as invalid input.

    The project writes `message` for the actor. MASE removes control
    characters, keeps at most 200 characters, and shows it in the actor's
    result after the reason phrase, when the actor can read the record.
    """

    def __init__(
        self, reason: str = "invalid_arguments", message: str | None = None
    ) -> None:
        if re.fullmatch(r"[a-z][a-z0-9_]{0,63}", reason) is None:
            raise ValueError("A rejection reason uses a-z, 0-9 and _")
        self.reason = reason
        self.message = (
            None
            if message is None
            else "".join(
                character
                for character in message
                if unicodedata.category(character) not in {"Cc", "Cf"}
            )[:MAX_REJECTION_MESSAGE]
            or None
        )
        super().__init__(message or reason)


@dataclass(frozen=True, slots=True, kw_only=True)
class ActionContext:
    """Supply identity, versions, and declared configuration to custom code.

    `participant_name` is the actor's declared name, the name that model
    participants see. Write it, not `participant_id`, into values that models
    read.
    """

    execution_id: ExecutionId
    participant_id: ParticipantId
    participant_name: str
    action: str
    target: str
    round: int
    version: int
    configuration: JsonValue = None


type CustomApply = Callable[
    [ActionContext, JsonValue, BaseModel, Mapping[str, JsonValue]], JsonValue
]


_NAMED_SCHEMAS = frozenset({"properties", "patternProperties", "$defs", "definitions"})


def _without_titles(value: JsonValue, *, names: bool = False) -> JsonValue:
    """Drop Pydantic's generated `title` labels; they only add tokens for a model.

    Keys of `properties` and `$defs` are field names, so a field called
    `title` stays.
    """
    if isinstance(value, list):
        return [_without_titles(item) for item in value]
    if not isinstance(value, dict):
        return value
    return {
        key: _without_titles(item, names=not names and key in _NAMED_SCHEMAS)
        for key, item in value.items()
        if names or key != "title" or not isinstance(item, str)
    }


@dataclass(frozen=True, slots=True, kw_only=True)
class CustomAction:
    """Describe a record transition supplied by trusted project code.

    `apply(context, value, arguments, reads)` returns the new record value. It
    must not change its inputs. `arguments` is an instance of the declared
    closed Pydantic model. `reads` is a read-only mapping from each declared
    record ID to its current value, whether or not the actor can read it. A
    lookup of an undeclared record raises `AuthoringError`. The engine owns authorization,
    version checks, and commit. The right that permits the action has the
    action's name.
    """

    name: str
    version: str
    apply: CustomApply
    description: str
    arguments: type[BaseModel]
    reads: tuple[ResourceId, ...] = ()
    configuration: JsonValue = None
    source_digest: str | None = None
    package_id: str | None = None
    package_digest: str | None = None
    configuration_bytes: bytes = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if re.fullmatch(r"[a-z][a-z0-9_]{0,63}", self.name) is None:
            raise ValueError("Action names use a-z, 0-9 and _, starting with a letter")
        if self.name in RESERVED_NAMES or self.name in {
            "read",
            "write",
            "share",
            "create",
        }:
            raise ValueError(f"Action name is reserved: {self.name}")
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", self.version) is None:
            raise ValueError("Action version must be an opaque version identifier")
        if not 1 <= len(self.description) <= 1024:
            raise ValueError("Action description must have 1 to 1024 characters")
        # Project code can pass any object; check the declared contract.
        arguments = cast(object, self.arguments)
        if not (isinstance(arguments, type) and issubclass(arguments, BaseModel)):
            raise ValueError("Action arguments must be a Pydantic model class")
        if self.arguments.model_config.get("extra") != "forbid":
            raise ValueError("Action arguments must forbid extra fields")
        if len(set(self.reads)) != len(self.reads):
            raise ValueError("Declared reads must be unique")
        for digest_value in (self.source_digest, self.package_digest):
            if (
                digest_value is not None
                and re.fullmatch(r"[0-9a-f]{64}", digest_value) is None
            ):
                raise ValueError("Digests must be lowercase SHA-256")
        if (self.package_id is None) != (self.package_digest is None):
            raise ValueError("Package ID and digest must appear together")
        try:
            encoded = canonical_bytes(self.configuration)
        except InvalidJSON as exc:
            raise ValueError("Action configuration must be valid JSON") from exc
        if len(encoded) > DEFAULT_MAX_BYTES:
            raise ValueError("Action configuration exceeds the 1 MiB limit")
        object.__setattr__(self, "configuration_bytes", encoded)

    def schema(self) -> dict[str, JsonValue]:
        """Return the JSON schema of the declared arguments."""
        schema = _without_titles(self.arguments.model_json_schema())
        assert isinstance(schema, dict)
        return schema


def custom_bindings(actions: tuple[CustomAction, ...]) -> dict[str, JsonValue]:
    """Return the retained identity of each custom action.

    Reject callables whose behavior can depend on hidden captured values.
    """
    bindings: dict[str, JsonValue] = {}
    for action in actions:
        if action.name in bindings:
            raise ValueError(f"Action name is already registered: {action.name}")
        function = action.apply
        if not inspect.isfunction(function):
            raise ValueError("Custom actions require a Python function")
        if function.__closure__:
            raise ValueError("Custom action functions cannot capture closure values")
        if function.__defaults__ or function.__kwdefaults__:
            raise ValueError("Custom action functions cannot declare defaults")
        if function.__dict__:
            raise ValueError("Custom action functions cannot carry attributes")
        source = inspect.getsourcefile(function)
        if source is None:
            raise ValueError("Custom actions require an inspectable source file")
        source_digest = hashlib.sha256(Path(source).read_bytes()).hexdigest()
        if action.source_digest is not None and source_digest != action.source_digest:
            raise ValueError("Custom action source differs from the declared digest")
        line = inspect.getsourcelines(function)[1]
        configuration: JsonValue = action.configuration
        binding: dict[str, JsonValue] = {
            "binding_version": 2,
            "version": action.version,
            "source_digest": source_digest,
            "callable": f"{function.__qualname__}:{line}",
            "description": action.description,
            "arguments_schema": action.schema(),
            "reads": list(action.reads),
            "configuration": configuration,
            "configuration_digest": hashlib.sha256(
                action.configuration_bytes
            ).hexdigest(),
        }
        if action.package_id is not None and action.package_digest is not None:
            binding["package_id"] = action.package_id
            binding["package_digest"] = action.package_digest
        bindings[action.name] = binding
    return bindings
