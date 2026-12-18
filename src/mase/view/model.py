"""Give scripted and model participants one typed view of their round.

`View.build` turns the ID-level content of a delivered view into names. The
renderer turns a `View` into JSON text for a model. Scripted policies use the
`View` directly and create actions with `View.act`.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from mase.encoding import JsonValue
from mase.references import action_label, message_reference
from mase.schema_types import ActionId, ParticipantId
from mase.schemas import Action, DeliveredView, ExecutionSpec, Outcome, Result
from mase.view.names import Names
from mase.view.reasons import reason_text
from mase.view.words import PLAIN, Words
from mase.world.actions import BUILTIN_ACTIONS
from mase.world.availability import ActionAccess
from mase.world.content import (
    ChannelChoices,
    DocumentChoices,
    FactoryChoices,
    MessageEntry,
    NoticeEntry,
    ResultEntry,
    ViewContent,
)
from mase.world.notices import render_notice_fields
from mase.world.resources import ResourceKind

ACTION_NAMESPACE = uuid5(NAMESPACE_URL, "https://mase.invalid/action")


@dataclass(frozen=True, slots=True)
class DocumentView:
    name: str
    type: str | None
    version: int
    size: int
    # None when the document is larger than the inline limit; read it instead.
    text: str | None
    resource_id: str
    you_can: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RecordView:
    name: str
    version: int
    value: JsonValue
    resource_id: str
    you_can: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ChannelView:
    name: str
    owner: str | None
    # None when the spec hides channel members.
    members: tuple[str, ...] | None
    # Participants with an open invitation; None when members are hidden.
    invited: tuple[str, ...] | None
    resource_id: str
    you_can: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class JoinableView:
    name: str
    join_mode: str
    resource_id: str


@dataclass(frozen=True, slots=True)
class WorkerChoice:
    participant: str
    available: bool


@dataclass(frozen=True, slots=True)
class DocumentChoice:
    document: str
    version: int


@dataclass(frozen=True, slots=True)
class FactoryView:
    kind: Literal["document", "channel", "worker"]
    limits: Mapping[str, int | None]
    allowed_types: tuple[str, ...] = ()
    allowed_members: tuple[str, ...] = ()
    join_mode: str | None = None
    inviters: str | None = None
    allow_leave: bool | None = None
    slots: tuple[WorkerChoice, ...] = ()
    documents: tuple[DocumentChoice, ...] = ()


@dataclass(frozen=True, slots=True)
class PermissionView:
    resource: str
    kind: str
    rights: tuple[str, ...]
    pending: tuple[str, ...]
    owner: str | None
    resource_id: str
    invited_by: str | None = None
    pending_membership: Literal["invite", "request"] | None = None
    join_requests: tuple[str, ...] = ()
    factory: FactoryView | None = None


@dataclass(frozen=True, slots=True)
class MessageView:
    channel: str
    sender: str
    round: int
    text: str | None
    body: JsonValue
    message_ref: str
    # The reference that models see, such as "Ada:4.1": the sender and its
    # action reference.
    label: str


@dataclass(frozen=True, slots=True)
class ResultView:
    action: str
    target: str
    round: int
    status: str
    reason: str | None
    version: int | None
    created: tuple[str, ...]
    outcome: Outcome
    reason_code: str | None
    action_id: str
    # The reference that the queued answer gave this action, such as "4.1".
    label: str
    preview: JsonValue = None
    message_ref: str | None = None
    # The sent message's reference that models see, such as "Ada:4.1".
    message_label: str | None = None
    # The details of the result, which `reason` describes.
    details: JsonValue = None


@dataclass(frozen=True, slots=True)
class NoticeView:
    kind: str
    fields: Mapping[str, JsonValue]


_STATUS = {Outcome.COMMITTED: "done", Outcome.STOPPED: "not applied"}


def _status(outcome: Outcome) -> str:
    return _STATUS.get(outcome, "refused")


def _texts(value: JsonValue) -> list[JsonValue]:
    return value if isinstance(value, list) else []


def _integer(value: JsonValue) -> int:
    if type(value) is not int:
        raise ValueError("View content has an invalid integer.")
    return value


@dataclass(slots=True)
class _Counter:
    value: int = 0


@dataclass(frozen=True, slots=True)
class View:
    """Hold one participant's view of one round, with names."""

    delivered: DeliveredView
    names: Names
    you: str
    horizon: int | None
    # Whether model input shows message references (`view.message_refs`).
    message_refs: bool
    # Whether model input shows a sent message in full in its result: only
    # without history (`memory_rounds=0`), where the result is its one copy.
    whole_messages: bool
    documents: tuple[DocumentView, ...]
    records: tuple[RecordView, ...]
    channels: tuple[ChannelView, ...]
    joinable: tuple[JoinableView, ...]
    permissions: tuple[PermissionView, ...]
    earlier_messages: tuple[MessageView, ...]
    messages: tuple[MessageView, ...]
    results: tuple[ResultView, ...]
    notices: tuple[NoticeView, ...]
    inherited: tuple[DocumentView, ...]
    available_actions: Mapping[str, tuple[str, ...]] = field(
        default_factory=dict[str, tuple[str, ...]]
    )
    # The words and rounds that model input shows (`view.words`,
    # `view.show_rounds`). The view itself keeps the MASE words.
    words: Words = PLAIN
    _actions: _Counter = field(default_factory=_Counter, repr=False, compare=False)

    @property
    def round(self) -> int:
        return self.delivered.round

    @property
    def participant_id(self) -> ParticipantId:
        return self.delivered.participant_id

    @property
    def is_empty(self) -> bool:
        """Return True when the round brought no message, result or notice."""
        return not (
            self.messages or self.earlier_messages or self.results or self.notices
        )

    @classmethod
    def build(
        cls,
        spec: ExecutionSpec,
        delivered: DeliveredView,
        *,
        events_only: bool = False,
    ) -> "View":
        """Build the view of a delivered view's content.

        With `events_only`, the content holds only messages, results and
        notices, as for a history turn.
        """
        content = ViewContent.from_json(delivered.content)
        visible = [item.resource_id for item in content.access] + [
            item.channel_id for item in content.joinable
        ]
        names = Names.build(
            spec,
            {key: item.to_json() for key, item in content.resources.items()},
            visible,
        )
        permissions = tuple(
            PermissionView(
                resource=names.resource(item.resource_id),
                kind=item.kind,
                rights=item.rights,
                pending=item.pending,
                owner=None if item.owner is None else names.participant(item.owner),
                resource_id=item.resource_id,
                factory=_factory(names, item.factory_details),
                pending_membership=_pending_membership(item.pending_membership),
                join_requests=tuple(
                    names.participant(actor) for actor in item.join_requests
                ),
                invited_by=None
                if item.invited_by is None
                else names.participant(item.invited_by),
            )
            for item in content.access
        )
        owners = {item.resource_id: item.owner for item in permissions}
        show_members = spec.view.show_channel_members
        factories = {item.factory_id: item.kind for item in spec.factories}
        rights = {item.resource_id: item for item in permissions}
        settings_of = {item.resource_id: item for item in content.access}

        def available(identity: str) -> tuple[str, ...]:
            item = rights.get(identity)
            if item is None:
                return ()
            settings = settings_of[identity]
            access = ActionAccess(
                ResourceKind(item.kind),
                frozenset(item.rights),
                owner=item.owner == names.participant(delivered.participant_id),
                pending=item.pending_membership == "invite",
                allow_leave=settings.allow_leave,
                joinable="read" not in item.rights
                and "read" not in item.pending
                and settings.join_mode in {"open", "request"},
                manage_requests=settings.join_mode == "request"
                and (
                    "share" in item.rights
                    or item.owner == names.participant(delivered.participant_id)
                ),
                member_invites=settings.inviters == "members",
                factory_kind=factories.get(identity),
            )
            actions = [item.name for item in BUILTIN_ACTIONS if access.allows(item)]
            if (
                access.kind in {ResourceKind.RECORD, ResourceKind.DOCUMENT}
                and "read" in access.rights
            ):
                actions.insert(
                    0,
                    "read_record"
                    if access.kind is ResourceKind.RECORD
                    else "read_document",
                )
            actions.extend(sorted(access.rights - {"read", "write", "share", "create"}))
            return tuple(actions)

        return cls(
            delivered=delivered,
            names=names,
            you=names.participant(delivered.participant_id),
            horizon=spec.rounds - 1 if spec.view.show_horizon else None,
            message_refs=spec.view.message_refs,
            whole_messages=spec.memory_rounds == 0,
            documents=()
            if events_only
            else tuple(
                _document(
                    names,
                    item.document_id,
                    item.media_type,
                    item.version,
                    item.bytes,
                    item.text,
                    available(item.document_id),
                )
                for item in content.documents
            ),
            records=()
            if events_only
            else tuple(
                RecordView(
                    name=names.resource(item.record_id),
                    version=item.version,
                    value=item.value,
                    resource_id=item.record_id,
                    # The value is shown in full, so reading it again adds nothing.
                    you_can=tuple(
                        name
                        for name in available(item.record_id)
                        if name != "read_record"
                    ),
                )
                for item in content.records
            ),
            channels=()
            if events_only
            else tuple(
                ChannelView(
                    name=names.resource(item.channel_id),
                    owner=owners.get(item.channel_id),
                    members=tuple(names.participant(member) for member in item.members)
                    if show_members
                    else None,
                    invited=tuple(names.participant(member) for member in item.invited)
                    if show_members
                    else None,
                    resource_id=item.channel_id,
                    you_can=available(item.channel_id),
                )
                for item in content.channels
            ),
            joinable=()
            if events_only
            else tuple(
                JoinableView(
                    name=names.resource(item.channel_id),
                    join_mode=item.join_mode,
                    resource_id=item.channel_id,
                )
                for item in content.joinable
            ),
            permissions=() if events_only else permissions,
            earlier_messages=tuple(
                _message(names, item) for item in content.earlier_messages
            ),
            messages=tuple(_message(names, item) for item in content.messages),
            results=_results(names, content.results, delivered.participant_id),
            notices=tuple(_notice(names, item) for item in content.notices),
            available_actions={
                item.resource_id: available(item.resource_id) for item in permissions
            },
            words=view_words(spec),
            inherited=()
            if events_only
            else tuple(
                _document(
                    names,
                    item.document_id,
                    item.media_type,
                    item.version,
                    None,
                    item.text if isinstance(item.text, str) else None,
                )
                for item in content.inherited
            ),
        )

    # Lookups

    def document(self, name: str) -> DocumentView | None:
        return next((item for item in self.documents if item.name == name), None)

    def record(self, name: str) -> RecordView | None:
        return next((item for item in self.records if item.name == name), None)

    def channel(self, name: str) -> ChannelView | None:
        return next((item for item in self.channels if item.name == name), None)

    def rights(self, name: str) -> tuple[str, ...]:
        """Return the active rights that the participant holds on a resource."""
        return next(
            (item.rights for item in self.permissions if item.resource == name), ()
        )

    def can(self, right: str, name: str) -> bool:
        return right in self.rights(name)

    # Actions

    def act(
        self,
        action: str,
        target: str,
        *,
        version: int | None = None,
        **arguments: JsonValue,
    ) -> Action:
        """Return an action on a named resource.

        Participant names in `participant`, `invite` and `worker` become IDs.
        For a record or document shown in the view, `version` defaults to the
        shown version. The action ID derives from participant, round and the
        number of actions created from this view.
        """
        resource_id = self.names.find_resource(target)
        if resource_id is None:
            resource_id = target
        if version is None:
            shown = next(
                (
                    item.version
                    for item in (*self.documents, *self.records)
                    if item.resource_id == resource_id
                ),
                None,
            )
            version = shown
        converted = dict(arguments)
        for key in ("participant", "worker"):
            value = converted.get(key)
            if isinstance(value, str):
                found = self.names.find_participant(value)
                converted[key] = value if found is None else str(found)
        invite = converted.get("invite")
        if isinstance(invite, list):
            converted["invite"] = [
                str(self.names.find_participant(item) or item)
                if isinstance(item, str)
                else item
                for item in invite
            ]
        index = self._actions.value
        self._actions.value += 1
        return Action(
            execution_id=self.delivered.execution_id,
            participant_id=self.delivered.participant_id,
            action_id=ActionId(
                uuid5(
                    ACTION_NAMESPACE,
                    f"{self.delivered.participant_id}:{self.round}:{index}",
                )
            ),
            name=action,
            target=resource_id,
            arguments=converted,
            expected_version=version,
        )


def _document(
    names: Names,
    document_id: str,
    media_type: str | None,
    version: int,
    size: int | None,
    text: str | None,
    you_can: tuple[str, ...] = (),
) -> DocumentView:
    return DocumentView(
        name=names.resource(document_id),
        type=media_type,
        version=version,
        size=len((text or "").encode()) if size is None else size,
        text=text,
        resource_id=document_id,
        you_can=you_can
        if text is None
        else tuple(name for name in you_can if name != "read_document"),
    )


def view_words(spec: ExecutionSpec) -> Words:
    """Return the words and rounds that the spec shows to model participants."""
    view = spec.view
    if not view.words and view.show_rounds:
        return PLAIN
    return Words(
        {str(key): value for key, value in view.words.items()}, view.show_rounds
    )


def _pending_membership(value: str | None) -> Literal["invite", "request"] | None:
    if value is None:
        return None
    if value == "invite":
        return "invite"
    if value == "request":
        return "request"
    raise ValueError("Pending membership has an unknown cause")


def _factory(names: Names, choices: FactoryChoices | None) -> FactoryView | None:
    if choices is None:
        return None
    if isinstance(choices, DocumentChoices):
        return FactoryView(
            kind=choices.kind,
            limits={
                "max_bytes": choices.max_bytes,
                "remaining_creations": choices.remaining_creations,
            },
            allowed_types=choices.allowed_types,
        )
    if isinstance(choices, ChannelChoices):
        return FactoryView(
            kind=choices.kind,
            limits={
                "remaining_creations": choices.remaining_creations,
                "max_members": choices.max_members,
                "max_lifetime_rounds": choices.max_lifetime_rounds,
            },
            allowed_members=tuple(
                names.participant(item) for item in choices.allowed_members
            ),
            join_mode=choices.join_mode,
            inviters=choices.inviters,
            allow_leave=choices.allow_leave,
        )
    return FactoryView(
        kind=choices.kind,
        limits={"max_lifetime_rounds": choices.max_lifetime_rounds},
        slots=tuple(
            WorkerChoice(names.participant(item.participant), item.available)
            for item in choices.slots
        ),
        documents=tuple(
            DocumentChoice(names.resource(item.document_id), item.version)
            for item in choices.documents
        ),
    )


def _message(names: Names, item: MessageEntry) -> MessageView:
    body = item.body
    sender = names.participant(item.sender)
    return MessageView(
        channel=names.resource(item.channel_id),
        sender=sender,
        round=item.round,
        text=body if isinstance(body, str) else None,
        body=None if isinstance(body, str) else body,
        message_ref=item.message_ref,
        label=f"{sender}:{action_label(item.round, item.ordinal)}",
    )


def _results(
    names: Names, items: Sequence[ResultEntry], participant: ParticipantId
) -> tuple[ResultView, ...]:
    """Return the result views, each labelled by its position in its round.

    One view holds every result of a round, and results commit in proposal
    order, so the position matches the queued answer's reference.
    """
    ordinals: dict[str, int] = {}
    counts: dict[int, int] = {}
    for item in sorted(items, key=lambda entry: (entry.round, entry.sequence)):
        counts[item.round] = counts.get(item.round, 0) + 1
        ordinals[item.action_id] = counts[item.round]
    return tuple(
        _result(
            names, item, participant, action_label(item.round, ordinals[item.action_id])
        )
        for item in items
    )


def _result(
    names: Names, item: ResultEntry, participant: ParticipantId, label: str
) -> ResultView:
    outcome = Outcome(item.outcome)
    sent = item.name == "send_message" and outcome is Outcome.COMMITTED
    details = item.details
    version = details.get("version") if isinstance(details, dict) else None
    return ResultView(
        action=item.name,
        target=names.resource(item.target),
        round=item.round,
        status=_status(outcome),
        reason=reason_text(item.reason, details),
        version=version if type(version) is int else None,
        # Only resources have names. A worker activation ID means nothing to
        # a model; the preview names the worker instead.
        created=tuple(
            names.resource(value) for value in item.created if value in names.labels
        ),
        outcome=outcome,
        reason_code=item.reason,
        action_id=item.action_id,
        label=label,
        preview=_preview(names, item.preview),
        message_ref=message_reference(str(participant), item.action_id)
        if sent
        else None,
        message_label=f"{names.participant(participant)}:{label}" if sent else None,
        details=details,
    )


def _preview(names: Names, value: JsonValue) -> JsonValue:
    if not isinstance(value, dict):
        return value
    result = value.copy()
    for key in ("participant", "worker"):
        participant = result.get(key)
        if isinstance(participant, str):
            result[key] = names.participant(participant)
    return result


def _notice(names: Names, item: NoticeEntry) -> NoticeView:
    fields = render_notice_fields(
        item.notice, dict(item.fields), names.participant, names.resource
    )
    return NoticeView(kind=item.notice, fields=fields)


def resource_kinds(kind: str) -> frozenset[ResourceKind]:
    return frozenset({ResourceKind(kind)})


@dataclass(frozen=True, slots=True)
class WorldState:
    """Expose settled operator state to a trusted completion rule."""

    round: int
    frontier_sequence: int
    records: tuple[RecordView, ...]
    documents: tuple[DocumentView, ...]
    channels: tuple[ChannelView, ...]
    messages: tuple[MessageView, ...]
    results: tuple[Result, ...]
    # Names of the records that were due this round and got no committed
    # write from their writer; see `RecordSpec.due_rounds`.
    missed_due: tuple[str, ...] = ()

    def record(self, name: str) -> RecordView | None:
        return next((item for item in self.records if item.name == name), None)

    def document(self, name: str) -> DocumentView | None:
        return next((item for item in self.documents if item.name == name), None)


def world_state(
    spec: ExecutionSpec,
    round_number: int,
    frontier: int,
    resources: list[dict[str, JsonValue]],
    channels: list[dict[str, JsonValue]],
    messages: tuple[MessageEntry, ...],
    results: tuple[Result, ...],
    missed_due: tuple[str, ...] = (),
) -> WorldState:
    """Build a detached operator view using the participant resource types."""
    labels: dict[str, JsonValue] = {
        str(item["resource_id"]): {
            "kind": item["kind"],
            "name": item["name"],
            "namespace": item.get("namespace"),
        }
        for item in resources
    }
    names = Names.build(spec, labels, labels)
    records = tuple(
        RecordView(
            names.resource(str(item["resource_id"])),
            _integer(item["version"]),
            item["value"],
            str(item["resource_id"]),
        )
        for item in resources
        if item["kind"] == "record"
    )
    documents = tuple(
        _document(
            names,
            str(item["resource_id"]),
            media_type
            if isinstance(media_type := item.get("media_type"), str)
            else None,
            _integer(item["version"]),
            None,
            text if isinstance(text := item["value"], str) else None,
        )
        for item in resources
        if item["kind"] == "document"
    )
    channel_views = tuple(
        ChannelView(
            names.resource(str(item["channel_id"])),
            None
            if item.get("owner") is None
            else names.participant(str(item["owner"])),
            tuple(names.participant(str(member)) for member in _texts(item["members"])),
            tuple(
                names.participant(str(member))
                for member in _texts(item.get("invited", []))
            ),
            str(item["channel_id"]),
        )
        for item in channels
    )
    return WorldState(
        round_number,
        frontier,
        records,
        documents,
        channel_views,
        tuple(_message(names, item) for item in messages),
        results,
        tuple(names.resource(item) for item in missed_due),
    )
