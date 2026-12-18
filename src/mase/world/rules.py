"""Apply one action to a state view and return its outcome and effects.

The rules are pure: they read only the state view, the action, and the static
context. They do not read the clock, randomness, or the environment. The engine
stores the effects; the verifier re-runs the rules on logged actions.

Each action has one rule function. `apply` selects it by the action name and
the target kind. A rule checks the arguments first and the actor's right
next. The first failed check gives the refusal, and a scope charge is the
last check. The sections are:

- records: `_set_record`, `_custom` (project code with declared reads);
- documents: `_change_document`, `_create_document`;
- channels: `_send_message`, `_create_channel`, membership (`_invite`,
  `_respond`, `_join`, `_leave`, `_remove_member`), and `_close`;
- access: `_share`, `_revoke`, and the revocation cascade;
- workers: `_activate_worker`.

`verify/invariants.py` checks the main properties again with its own code.
"""

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Literal
from uuid import uuid5

from pydantic import BaseModel, ValidationError

from mase.authoring_errors import AuthoringError, AuthoringReason
from mase.encoding import InvalidJSON, JsonValue, canonical_bytes, parse_json
from mase.schema_types import ActivationId, ParticipantId
from mase.schemas import (
    Action,
    ExecutionSpec,
    Outcome,
    Scheduled,
    interventions_by_round,
)
from mase.world.access import (
    CREATE,
    READ,
    SHARE,
    STANDARD_RIGHTS,
    WRITE,
    AccessRow,
    Cause,
    ParticipantIndex,
    RowStatus,
)
from mase.world.actions import (
    ACCESS_TARGETS,
    BUILTIN,
    AccessArguments,
    ActionContext,
    ActionRejected,
    ActivateWorkerArguments,
    AppendDocumentArguments,
    CreateChannelArguments,
    CreateDocumentArguments,
    CustomAction,
    EditDocumentArguments,
    NoArguments,
    ParticipantArguments,
    RespondInvitationArguments,
    SendMessageArguments,
    SetRecordArguments,
    WriteDocumentArguments,
)
from mase.world.content_schema import mismatch
from mase.world.effects import (
    AccessChanged,
    ChannelSettings,
    DocumentChanged,
    Effect,
    MessageSent,
    NoticeIssued,
    RecordChanged,
    ResourceClosed,
    ResourceCreated,
    UsageCharged,
    WorkerRequested,
)
from mase.world.inbox import recipients
from mase.world.resources import (
    ChannelFactory,
    DocumentFactory,
    FactorySpec,
    Inviters,
    JoinMode,
    ResourceKind,
    ScopeSpec,
    WorkerFactory,
    WriteCheck,
    media_type_for,
)
from mase.world.state import Resource, StateView, usage_key

type Details = dict[str, JsonValue]


@dataclass(frozen=True, slots=True)
class RuleContext:
    """Hold the static inputs that every rule may read."""

    spec: ExecutionSpec
    index: ParticipantIndex
    customs: Mapping[str, CustomAction]
    factories: Mapping[str, FactorySpec]
    scopes: Mapping[str, ScopeSpec]
    # Resolved once, so starting a round reads only that round's changes.
    interventions_by_round: Mapping[int, Scheduled]
    # The declared shape of each record that has one.
    record_schemas: Mapping[str, JsonValue]
    # Lookups that the rules and views need for each action or view.
    names: Mapping[ParticipantId, str]
    declared: frozenset[str]

    @classmethod
    def build(
        cls, spec: ExecutionSpec, customs: Mapping[str, CustomAction]
    ) -> "RuleContext":
        index = spec.participant_index()
        return cls(
            spec=spec,
            index=index,
            customs=dict(customs),
            factories={item.factory_id: item for item in spec.factories},
            scopes={item.scope_id: item for item in spec.scopes},
            interventions_by_round=interventions_by_round(index, spec.interventions),
            record_schemas={
                item.record_id: item.value_schema
                for item in spec.records
                if item.value_schema is not None
            },
            names={item.participant_id: item.name for item in spec.participants},
            declared=frozenset(spec.resource_kinds()),
        )


@dataclass(frozen=True, slots=True)
class Applied:
    """Return the outcome, visible details, and effects of one action."""

    outcome: Outcome
    reason: str | None = None
    created: tuple[str, ...] = ()
    details: Details = field(default_factory=dict[str, JsonValue])
    effects: tuple[Effect, ...] = ()


def refuse(outcome: Outcome, reason: str, details: Details | None = None) -> Applied:
    return Applied(outcome, reason, details=details or {})


def _shape(context: RuleContext, resource_id: str, value: JsonValue) -> Applied | None:
    """Refuse a value that does not match the record schema."""
    schema = context.record_schemas.get(resource_id)
    found = None if schema is None else mismatch(value, schema)
    return (
        None
        if found is None
        else refuse(Outcome.INVALID, "invalid_value", {"message": found})
    )


def _arguments[Model: BaseModel](model: type[Model], action: Action) -> Model | None:
    try:
        return model.model_validate_json(canonical_bytes(action.arguments))
    except (ValidationError, InvalidJSON):
        return None


def _active(state: StateView, holder: ParticipantId, resource: str, right: str) -> bool:
    row = state.row(holder, resource, right)
    return row is not None and row.status is RowStatus.ACTIVE


def _version_conflict(
    state: StateView, resource: Resource, action: Action
) -> Applied | None:
    # The check protects content that the writer has seen. A writer without
    # read cannot see the content or its version, so it writes unchecked.
    if (
        resource.write_check is WriteCheck.VERSION
        and _active(state, action.participant_id, resource.resource_id, READ)
        and action.expected_version != resource.version
    ):
        return refuse(
            Outcome.CONFLICT,
            "version_conflict",
            {"current_version": resource.version},
        )
    return None


class _Rows:
    """Allocate row IDs for the rows that one action creates."""

    def __init__(self, state: StateView) -> None:
        self._next = state.next_row_id()

    def new(
        self,
        holder: ParticipantId,
        resource_id: str,
        right: str,
        status: RowStatus,
        cause: Cause,
        grantor: ParticipantId | None = None,
        parent_row: int | None = None,
    ) -> AccessChanged:
        row_id = self._next
        self._next += 1
        return AccessChanged(
            row_id=row_id,
            holder=holder,
            resource_id=resource_id,
            right=right,
            from_status=None,
            to_status=status,
            grantor=grantor,
            parent_row=parent_row,
            cause=cause,
        )


def change_row(row: AccessRow, status: RowStatus, cause: Cause) -> AccessChanged:
    return AccessChanged(
        row_id=row.row_id,
        holder=row.holder,
        resource_id=row.resource_id,
        right=row.right,
        from_status=row.status,
        to_status=status,
        grantor=row.grantor,
        parent_row=row.parent_row,
        cause=cause,
    )


def revoke_tree(
    state: StateView, rows: list[AccessRow], cause: Cause
) -> list[AccessChanged]:
    """Revoke rows and every row whose parent chain reaches them."""
    changes: list[AccessChanged] = []
    seen: set[int] = set()
    pending = list(rows)
    first = {row.row_id for row in rows}
    while pending:
        row = pending.pop(0)
        if row.row_id in seen or row.status is RowStatus.REVOKED:
            continue
        seen.add(row.row_id)
        changes.append(
            change_row(
                row, RowStatus.REVOKED, cause if row.row_id in first else Cause.CASCADE
            )
        )
        pending.extend(state.children(row.row_id))
    return changes


def _scope_charge(
    context: RuleContext,
    state: StateView,
    scope_id: str | None,
    counters: dict[str, int],
) -> UsageCharged | Applied | None:
    """Return the scope charge, a refusal when a limit is exceeded, or None."""
    if scope_id is None:
        return None
    scope = context.scopes[scope_id]
    usage = state.usage(usage_key(scope_id, None, None))
    for key, delta in counters.items():
        limit: int | None = getattr(scope, f"max_{key}")
        if limit is not None and usage.get(key, 0) + delta > limit:
            return refuse(Outcome.EXHAUSTED, "scope_limit")
    return UsageCharged(scope_id=scope_id, counters=counters)


def _created_id(context: RuleContext, prefix: str, action: Action) -> str:
    return f"{prefix}-" + str(
        uuid5(context.spec.execution_id, f"{action.participant_id}:{action.action_id}")
    )


# Records and custom actions


def _set_record(
    state: StateView, context: RuleContext, action: Action, resource: Resource
) -> Applied:
    arguments = _arguments(SetRecordArguments, action)
    if arguments is None:
        return refuse(Outcome.INVALID, "invalid_arguments")
    if not _active(state, action.participant_id, resource.resource_id, WRITE):
        return refuse(Outcome.DENIED, "no_permission")
    if (conflict := _version_conflict(state, resource, action)) is not None:
        return conflict
    if len(canonical_bytes(arguments.value)) > context.spec.limits.max_record_bytes:
        return refuse(Outcome.EXHAUSTED, "size_limit")
    if (invalid := _shape(context, resource.resource_id, arguments.value)) is not None:
        return invalid
    version = resource.version + 1
    return Applied(
        Outcome.COMMITTED,
        details={"version": version},
        effects=(
            RecordChanged(
                resource_id=resource.resource_id, version=version, value=arguments.value
            ),
        ),
    )


class _DeclaredReads(Mapping[str, JsonValue]):
    """Give custom action code the values of its declared reads, read-only.

    A lookup of another record raises `AuthoringError` with the record ID, so
    the diagnostic of the failed run names the missing declaration.
    """

    __slots__ = ("_values",)

    def __init__(self, values: dict[str, JsonValue]) -> None:
        self._values = values

    def __getitem__(self, key: str) -> JsonValue:
        try:
            return self._values[key]
        except KeyError:
            raise AuthoringError(
                AuthoringReason.UNDECLARED_READ, str(key)[:128]
            ) from None

    def __contains__(self, key: object) -> bool:
        return key in self._values

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)


def _custom(
    state: StateView,
    context: RuleContext,
    action: Action,
    resource: Resource,
    custom: CustomAction,
    run_custom: bool,
) -> Applied:
    # Without project code the argument model is unknown; the verifier then
    # checks authority, versions, and reads, and takes the logged outcome.
    arguments = _arguments(custom.arguments, action) if run_custom else None
    if run_custom and arguments is None:
        return refuse(Outcome.INVALID, "invalid_arguments")
    if not _active(state, action.participant_id, resource.resource_id, custom.name):
        return refuse(Outcome.DENIED, "no_permission")
    if (conflict := _version_conflict(state, resource, action)) is not None:
        return conflict
    reads: dict[str, JsonValue] = {}
    pairs: list[tuple[str, int]] = []
    for record_id in custom.reads:
        read = state.resource(record_id)
        if read is None or read.kind is not ResourceKind.RECORD:
            raise LookupError(f"Declared read is not a record: {record_id}")
        reads[record_id] = _copy(read.value)
        pairs.append((record_id, read.version))
    version = resource.version + 1
    if not run_custom:
        # The verifier cannot run project code. It checks the logged value.
        return Applied(
            Outcome.COMMITTED,
            details={"version": version},
            effects=(
                RecordChanged(
                    resource_id=resource.resource_id,
                    version=version,
                    value=None,
                    reads=tuple(pairs),
                ),
            ),
        )
    assert arguments is not None
    try:
        value = custom.apply(
            ActionContext(
                execution_id=context.spec.execution_id,
                participant_id=action.participant_id,
                participant_name=context.names[action.participant_id],
                action=action.name,
                target=resource.resource_id,
                round=state.round,
                version=resource.version,
                configuration=parse_json(custom.configuration_bytes),
            ),
            _copy(resource.value),
            arguments,
            _DeclaredReads(reads),
        )
    except ActionRejected as rejection:
        return refuse(
            Outcome.INVALID,
            rejection.reason,
            None if rejection.message is None else {"message": rejection.message},
        )
    try:
        encoded = canonical_bytes(value)
    except InvalidJSON:
        return refuse(Outcome.INVALID, "invalid_result")
    if len(encoded) > context.spec.limits.max_record_bytes:
        return refuse(Outcome.EXHAUSTED, "size_limit")
    if (invalid := _shape(context, resource.resource_id, value)) is not None:
        return invalid
    return Applied(
        Outcome.COMMITTED,
        details={"version": version},
        effects=(
            RecordChanged(
                resource_id=resource.resource_id,
                version=version,
                value=parse_json(encoded, max_bytes=len(encoded)),
                reads=tuple(pairs),
            ),
        ),
    )


def _copy(value: JsonValue) -> JsonValue:
    encoded = canonical_bytes(value)
    return parse_json(encoded, max_bytes=len(encoded))


# Documents


def _document_limit(context: RuleContext, resource: Resource) -> int:
    factory = context.factories.get(resource.factory_id or "")
    if isinstance(factory, DocumentFactory):
        return min(factory.max_bytes, context.spec.limits.max_document_bytes)
    return context.spec.limits.max_document_bytes


def _document_size(
    state: StateView, context: RuleContext, limit: int, text: str, replaced: str = ""
) -> Applied | None:
    """Refuse a text above its limit, or one that the total cannot hold.

    The total counts the documents as they are, so a change adds only the
    difference to the text that it replaces.
    """
    size = len(text.encode())
    if size > limit:
        return refuse(Outcome.EXHAUSTED, "size_limit")
    growth = size - len(replaced.encode())
    if state.document_bytes() + growth > context.spec.limits.max_total_document_bytes:
        return refuse(Outcome.EXHAUSTED, "total_limit")
    return None


def _change_document(
    state: StateView, context: RuleContext, action: Action, resource: Resource
) -> Applied:
    current = resource.value if isinstance(resource.value, str) else ""
    version = resource.version + 1
    write = append = edit = None
    if action.name == "write_document":
        write = _arguments(WriteDocumentArguments, action)
        parsed = write is not None
    elif action.name == "append_document":
        append = _arguments(AppendDocumentArguments, action)
        parsed = append is not None
    else:
        edit = _arguments(EditDocumentArguments, action)
        parsed = edit is not None
    if not parsed:
        return refuse(Outcome.INVALID, "invalid_arguments")
    if not _active(state, action.participant_id, resource.resource_id, WRITE):
        return refuse(Outcome.DENIED, "no_permission")
    if (conflict := _version_conflict(state, resource, action)) is not None:
        return conflict
    target = resource.resource_id
    if write is not None:
        change = DocumentChanged(
            resource_id=target, version=version, change="write", text=write.text
        )
    elif append is not None:
        change = DocumentChanged(
            resource_id=target, version=version, change="append", text=append.text
        )
    else:
        assert edit is not None
        first = current.find(edit.old_text)
        if first < 0:
            return refuse(Outcome.INVALID, "old_text_not_found")
        if current.find(edit.old_text, first + 1) >= 0:
            return refuse(Outcome.INVALID, "old_text_not_unique")
        change = DocumentChanged(
            resource_id=target,
            version=version,
            change="edit",
            text=edit.new_text,
            old_text=edit.old_text,
            at=first,
        )
    text = change.applied(current)
    limit = _document_limit(context, resource)
    if (size := _document_size(state, context, limit, text, current)) is not None:
        return size
    effects: list[Effect] = [change]
    factory = context.factories.get(resource.factory_id or "")
    if factory is not None:
        charge = _scope_charge(
            context,
            state,
            factory.scope_id,
            {"document_bytes": len(text.encode()) - len(current.encode())},
        )
        if isinstance(charge, Applied):
            return charge
        if charge is not None:
            effects.append(charge)
    return Applied(
        Outcome.COMMITTED, details={"version": version}, effects=tuple(effects)
    )


def _create_document(
    state: StateView, context: RuleContext, action: Action, factory: DocumentFactory
) -> Applied:
    arguments = _arguments(CreateDocumentArguments, action)
    if arguments is None:
        return refuse(Outcome.INVALID, "invalid_arguments")
    actor = action.participant_id
    if not _active(state, actor, factory.factory_id, CREATE):
        return refuse(Outcome.DENIED, "no_permission")
    media_type = arguments.media_type or media_type_for(arguments.name)
    if media_type is None:
        return refuse(Outcome.INVALID, "unknown_type")
    if media_type not in factory.allowed_types:
        return refuse(Outcome.INVALID, "type_not_allowed")
    if state.name_taken(ResourceKind.DOCUMENT, actor, arguments.name):
        return refuse(Outcome.INVALID, "name_exists")
    created = state.usage(usage_key(None, factory.factory_id, actor)).get("created", 0)
    if factory.max_per_creator is not None and created >= factory.max_per_creator:
        return refuse(Outcome.EXHAUSTED, "creator_limit")
    limit = min(factory.max_bytes, context.spec.limits.max_document_bytes)
    if (size := _document_size(state, context, limit, arguments.text)) is not None:
        return size
    charge = _scope_charge(
        context,
        state,
        factory.scope_id,
        {"created_documents": 1, "document_bytes": len(arguments.text.encode())},
    )
    if isinstance(charge, Applied):
        return charge
    document_id = _created_id(context, "document", action)
    index = context.index
    others = index.ceiling(factory.created_ceiling)
    # The creator can share only when someone else may receive a right.
    owner_rights = (
        (READ, WRITE, SHARE)
        if any(index.names_other(refs, actor) for refs in others.values())
        else (READ, WRITE)
    )
    rows = _Rows(state)
    effects: list[Effect] = [
        ResourceCreated(
            resource_id=document_id,
            resource_kind=ResourceKind.DOCUMENT,
            name=arguments.name,
            namespace=actor,
            owner=actor,
            factory_id=factory.factory_id,
            write_check=factory.write_check,
            media_type=media_type,
            ceiling=index.ceiling(
                {right: (str(actor),) for right in owner_rights}, others
            ),
        ),
        DocumentChanged(
            resource_id=document_id, version=0, change="create", text=arguments.text
        ),
        *(
            rows.new(actor, document_id, right, RowStatus.ACTIVE, Cause.CREATE)
            for right in owner_rights
        ),
        UsageCharged(
            factory_id=factory.factory_id, creator=actor, counters={"created": 1}
        ),
    ]
    if charge is not None:
        effects.append(charge)
    return Applied(
        Outcome.COMMITTED,
        created=(document_id,),
        details={"version": 0},
        effects=tuple(effects),
    )


# Channels


def _members(state: StateView, channel_id: str) -> tuple[AccessRow, ...]:
    return state.rows(channel_id, READ)


def _member_rights(
    state: StateView, channel_id: str, holder: ParticipantId
) -> list[str]:
    return [
        right for right in (READ, WRITE) if state.in_ceiling(channel_id, holder, right)
    ]


def _member_limit(
    state: StateView, channel: ChannelSettings, channel_id: str
) -> Applied | None:
    if channel.max_members is not None and len(_members(state, channel_id)) >= (
        channel.max_members
    ):
        return refuse(Outcome.EXHAUSTED, "member_limit")
    return None


def _send_message(
    state: StateView, context: RuleContext, action: Action, resource: Resource
) -> Applied:
    arguments = _arguments(SendMessageArguments, action)
    if arguments is None:
        return refuse(Outcome.INVALID, "invalid_arguments")
    if not _active(state, action.participant_id, resource.resource_id, WRITE):
        return refuse(Outcome.DENIED, "no_permission")
    channel = state.channel(resource.resource_id) or ChannelSettings()
    form = "text" if arguments.text is not None else "body"
    if channel.message_form not in {form, "any"}:
        return refuse(Outcome.INVALID, "message_form")
    if form == "body" and channel.body_schema is not None:
        found = mismatch(arguments.body, channel.body_schema, "body")
        if found is not None:
            return refuse(Outcome.INVALID, "invalid_body", {"message": found})
    body: JsonValue = arguments.text if arguments.text is not None else arguments.body
    size = len(canonical_bytes(body))
    if size > context.spec.limits.max_message_bytes:
        return refuse(Outcome.EXHAUSTED, "message_limit")
    budget = channel.max_messages_per_round
    if budget is not None and (
        state.messages_in_round(resource.resource_id, state.round) >= budget
    ):
        return refuse(Outcome.EXHAUSTED, "channel_budget")
    effects: list[Effect] = [
        MessageSent(
            channel_id=resource.resource_id,
            sender=action.participant_id,
            body=body,
        )
    ]
    charge = (
        _scope_charge(
            context,
            state,
            channel.scope_id,
            {
                "messages": 1,
                "recipient_deliveries": len(
                    recipients(state, resource.resource_id, action.participant_id)
                ),
                "retained_message_bytes": size,
            },
        )
        if channel.scope_id is not None
        else None
    )
    if isinstance(charge, Applied):
        return charge
    if charge is not None:
        effects.append(charge)
    return Applied(Outcome.COMMITTED, effects=tuple(effects))


def _notice(recipient: ParticipantId, notice: str, **fields: JsonValue) -> NoticeIssued:
    return NoticeIssued(
        recipient=recipient,
        notice=notice,
        fields={key: value for key, value in fields.items() if value is not None},
    )


def _create_channel(
    state: StateView, context: RuleContext, action: Action, factory: ChannelFactory
) -> Applied:
    arguments = _arguments(CreateChannelArguments, action)
    if arguments is None:
        return refuse(Outcome.INVALID, "invalid_arguments")
    actor = action.participant_id
    if not _active(state, actor, factory.factory_id, CREATE):
        return refuse(Outcome.DENIED, "no_permission")
    index = context.index
    allowed = index.canonical(factory.allowed_members)
    if not index.covers(allowed, actor):
        return refuse(Outcome.DENIED, "not_allowed")
    if actor in arguments.invite:
        return refuse(Outcome.INVALID, "invite_self")
    if not all(index.covers(allowed, invitee) for invitee in arguments.invite):
        return refuse(Outcome.INVALID, "not_allowed")
    if 1 + len(arguments.invite) > factory.max_members:
        return refuse(Outcome.EXHAUSTED, "member_limit")
    lifetime = arguments.lifetime_rounds or factory.max_lifetime_rounds
    if (
        factory.max_lifetime_rounds is not None
        and lifetime is not None
        and lifetime > factory.max_lifetime_rounds
    ):
        return refuse(Outcome.INVALID, "lifetime_limit")
    if state.name_taken(ResourceKind.CHANNEL, actor, arguments.name):
        return refuse(Outcome.INVALID, "name_exists")
    created = state.usage(usage_key(None, factory.factory_id, actor)).get("created", 0)
    if factory.max_per_creator is not None and created >= factory.max_per_creator:
        return refuse(Outcome.EXHAUSTED, "creator_limit")
    charge = _scope_charge(
        context, state, factory.scope_id, {"live_channels": 1, "created_channels": 1}
    )
    if isinstance(charge, Applied):
        return charge
    channel_id = _created_id(context, "channel", action)
    owner_rights = (READ, WRITE, SHARE)
    rows = _Rows(state)
    effects: list[Effect] = [
        ResourceCreated(
            resource_id=channel_id,
            resource_kind=ResourceKind.CHANNEL,
            name=arguments.name,
            namespace=actor,
            owner=actor,
            factory_id=factory.factory_id,
            channel=ChannelSettings(
                join_mode=factory.join_mode,
                inviters=factory.inviters,
                max_members=factory.max_members,
                history_for_newcomers=factory.history_for_newcomers,
                allow_leave=factory.allow_leave,
                max_messages_per_round=factory.max_messages_per_round,
                message_form=factory.message_form,
                body_schema=factory.body_schema,
                expires_round=None if lifetime is None else state.round + 1 + lifetime,
                scope_id=factory.scope_id,
                keep_rounds=factory.keep_rounds,
            ),
            ceiling=index.ceiling(
                {right: (str(actor),) for right in owner_rights},
                {right: allowed for right in factory.member_rights},
            ),
        ),
        *(
            rows.new(actor, channel_id, right, RowStatus.ACTIVE, Cause.CREATE)
            for right in owner_rights
        ),
    ]
    for invitee in index.sort(arguments.invite):
        effects.extend(
            rows.new(invitee, channel_id, right, RowStatus.PENDING, Cause.INVITE, actor)
            for right in factory.member_rights
        )
        effects.append(_notice(invitee, "invited", channel=channel_id, by=str(actor)))
    effects.append(
        UsageCharged(
            factory_id=factory.factory_id, creator=actor, counters={"created": 1}
        )
    )
    if charge is not None:
        effects.append(charge)
    return Applied(Outcome.COMMITTED, created=(channel_id,), effects=tuple(effects))


def _invite(
    state: StateView, context: RuleContext, action: Action, resource: Resource
) -> Applied:
    arguments = _arguments(ParticipantArguments, action)
    if arguments is None:
        return refuse(Outcome.INVALID, "invalid_arguments")
    actor, target = action.participant_id, arguments.participant
    channel = state.channel(resource.resource_id) or ChannelSettings()
    permitted = _active(state, actor, resource.resource_id, SHARE) or (
        channel.inviters is Inviters.MEMBERS
        and _active(state, actor, resource.resource_id, READ)
    )
    if not permitted:
        return refuse(Outcome.DENIED, "no_permission")
    if target not in context.index:
        return refuse(Outcome.INVALID, "unknown_participant")
    if target == actor:
        return refuse(Outcome.INVALID, "invite_self")
    existing = state.row(target, resource.resource_id, READ)
    if existing is not None:
        return refuse(
            Outcome.INVALID,
            "already_member"
            if existing.status is RowStatus.ACTIVE
            else "already_invited",
        )
    rights = _member_rights(state, resource.resource_id, target)
    if READ not in rights:
        return refuse(Outcome.DENIED, "not_allowed")
    if (limit := _member_limit(state, channel, resource.resource_id)) is not None:
        return limit
    rows = _Rows(state)
    effects: list[Effect] = [
        rows.new(
            target, resource.resource_id, right, RowStatus.PENDING, Cause.INVITE, actor
        )
        for right in rights
        if state.row(target, resource.resource_id, right) is None
    ]
    effects.append(
        _notice(target, "invited", channel=resource.resource_id, by=str(actor))
    )
    return Applied(Outcome.COMMITTED, effects=tuple(effects))


def _open_rows(
    state: StateView, resource_id: str, holder: ParticipantId
) -> list[AccessRow]:
    return [row for row in state.holder_rows(holder) if row.resource_id == resource_id]


def _respond(
    state: StateView, context: RuleContext, action: Action, resource: Resource
) -> Applied:
    del context
    arguments = _arguments(RespondInvitationArguments, action)
    if arguments is None:
        return refuse(Outcome.INVALID, "invalid_arguments")
    actor = action.participant_id
    channel_id = resource.resource_id
    if arguments.participant is None:
        target, expected, recipient_role = actor, Cause.INVITE, "inviter"
    else:
        if not (resource.owner == actor or _active(state, actor, channel_id, SHARE)):
            return refuse(Outcome.DENIED, "no_permission")
        target, expected, recipient_role = (
            arguments.participant,
            Cause.REQUEST,
            "requester",
        )
    pending = [
        row
        for row in _open_rows(state, channel_id, target)
        if row.status is RowStatus.PENDING and row.cause is expected
    ]
    if not any(row.right == READ for row in pending):
        return refuse(
            Outcome.INVALID,
            "no_invitation" if expected is Cause.INVITE else "no_request",
        )
    status = RowStatus.ACTIVE if arguments.accept else RowStatus.REVOKED
    cause = Cause.ACCEPT if arguments.accept else Cause.DECLINE
    effects: list[Effect] = [change_row(row, status, cause) for row in pending]
    if recipient_role == "inviter":
        inviter = next(row.grantor for row in pending if row.right == READ)
        if inviter is not None and inviter != actor:
            effects.append(
                _notice(
                    inviter,
                    "invitation_accepted"
                    if arguments.accept
                    else "invitation_declined",
                    channel=channel_id,
                    by=str(actor),
                )
            )
    else:
        effects.append(
            _notice(
                target,
                "join_accepted" if arguments.accept else "join_declined",
                channel=channel_id,
                by=str(actor),
            )
        )
    return Applied(Outcome.COMMITTED, effects=tuple(effects))


def _channel_managers(state: StateView, resource: Resource) -> list[ParticipantId]:
    if resource.owner is not None:
        return [resource.owner]
    return [
        row.holder
        for row in state.rows(resource.resource_id, SHARE)
        if row.status is RowStatus.ACTIVE
    ]


def _join(
    state: StateView, context: RuleContext, action: Action, resource: Resource
) -> Applied:
    if _arguments(NoArguments, action) is None:
        return refuse(Outcome.INVALID, "invalid_arguments")
    actor = action.participant_id
    channel_id = resource.resource_id
    channel = state.channel(channel_id) or ChannelSettings()
    if channel.join_mode is JoinMode.INVITE:
        return refuse(Outcome.DENIED, "invite_only")
    existing = state.row(actor, channel_id, READ)
    if existing is not None:
        return refuse(
            Outcome.INVALID,
            "already_member"
            if existing.status is RowStatus.ACTIVE
            else "already_invited",
        )
    rights = _member_rights(state, channel_id, actor)
    if READ not in rights:
        return refuse(Outcome.DENIED, "not_allowed")
    if (limit := _member_limit(state, channel, channel_id)) is not None:
        return limit
    rows = _Rows(state)
    open_join = channel.join_mode is JoinMode.OPEN
    effects: list[Effect] = [
        rows.new(
            actor,
            channel_id,
            right,
            RowStatus.ACTIVE if open_join else RowStatus.PENDING,
            Cause.JOIN if open_join else Cause.REQUEST,
        )
        for right in rights
        if state.row(actor, channel_id, right) is None
    ]
    for manager in context.index.sort(
        item for item in _channel_managers(state, resource) if item != actor
    ):
        effects.append(
            _notice(
                manager,
                "joined" if open_join else "join_requested",
                channel=channel_id,
                by=str(actor),
            )
        )
    return Applied(Outcome.COMMITTED, effects=tuple(effects))


def _leave(
    state: StateView, context: RuleContext, action: Action, resource: Resource
) -> Applied:
    del context
    if _arguments(NoArguments, action) is None:
        return refuse(Outcome.INVALID, "invalid_arguments")
    actor = action.participant_id
    if not _active(state, actor, resource.resource_id, READ):
        return refuse(Outcome.INVALID, "not_member")
    settings = state.channel(resource.resource_id)
    if settings is not None and not settings.allow_leave:
        return refuse(Outcome.DENIED, "leave_disabled")
    effects: list[Effect] = list(
        revoke_tree(state, _open_rows(state, resource.resource_id, actor), Cause.LEAVE)
    )
    if resource.owner is not None and resource.owner != actor:
        effects.append(
            _notice(resource.owner, "left", channel=resource.resource_id, by=str(actor))
        )
    return Applied(Outcome.COMMITTED, effects=tuple(effects))


def _remove(
    state: StateView, context: RuleContext, action: Action, resource: Resource
) -> Applied:
    arguments = _arguments(ParticipantArguments, action)
    if arguments is None:
        return refuse(Outcome.INVALID, "invalid_arguments")
    actor, target = action.participant_id, arguments.participant
    if not (
        resource.owner == actor or _active(state, actor, resource.resource_id, SHARE)
    ):
        return refuse(Outcome.DENIED, "no_permission")
    return _remove_member(state, context, resource, actor, target, Cause.REMOVE)


def _remove_member(
    state: StateView,
    context: RuleContext,
    resource: Resource,
    actor: ParticipantId,
    target: ParticipantId,
    cause: Cause,
) -> Applied:
    del context
    if target == resource.owner:
        return refuse(Outcome.INVALID, "cannot_remove_owner")
    rows = _open_rows(state, resource.resource_id, target)
    if not rows:
        return refuse(Outcome.INVALID, "not_member")
    effects: list[Effect] = list(revoke_tree(state, rows, cause))
    effects.extend(_cascade_notices(effects, target, resource.resource_id, actor))
    effects.append(
        _notice(target, "removed", channel=resource.resource_id, by=str(actor))
    )
    return Applied(Outcome.COMMITTED, effects=tuple(effects))


def _cascade_notices(
    effects: list[Effect],
    target: ParticipantId,
    resource_id: str,
    actor: ParticipantId | None,
) -> list[Effect]:
    """Tell holders who lost rows through the cascade, once each."""
    notices: list[Effect] = []
    seen: set[ParticipantId] = {target}
    for effect in effects:
        if (
            isinstance(effect, AccessChanged)
            and effect.cause is Cause.CASCADE
            and effect.holder not in seen
        ):
            seen.add(effect.holder)
            notices.append(
                _notice(
                    effect.holder,
                    "access_revoked",
                    resource=resource_id,
                    by=None if actor is None else str(actor),
                )
            )
    return notices


def close_channel_effects(
    state: StateView,
    resource: Resource,
    reason: Literal["closed", "expired"],
    actor: ParticipantId | None,
) -> list[Effect]:
    """Close a channel: revoke all rows, notify members, and release the count.

    Members, invitees, and requesters receive the notice. Their pending
    invitation or join request ends with the channel.
    """
    channel = state.channel(resource.resource_id) or ChannelSettings()
    rows = list(state.rows(resource.resource_id))
    effects: list[Effect] = [
        ResourceClosed(resource_id=resource.resource_id, reason=reason)
    ]
    effects.extend(
        change_row(
            row,
            RowStatus.REVOKED,
            Cause.CLOSE if reason == "closed" else Cause.EXPIRY,
        )
        for row in rows
    )
    notified: set[ParticipantId] = set()
    for row in rows:
        if (
            row.right == READ
            and row.status in {RowStatus.ACTIVE, RowStatus.PENDING}
            and row.holder != actor
            and row.holder not in notified
        ):
            notified.add(row.holder)
            effects.append(
                _notice(
                    row.holder,
                    "channel_closed" if reason == "closed" else "channel_expired",
                    channel=resource.resource_id,
                )
            )
    if channel.scope_id is not None:
        effects.append(
            UsageCharged(scope_id=channel.scope_id, counters={"live_channels": -1})
        )
    return effects


def _close(
    state: StateView, context: RuleContext, action: Action, resource: Resource
) -> Applied:
    del context
    if _arguments(NoArguments, action) is None:
        return refuse(Outcome.INVALID, "invalid_arguments")
    if resource.owner is None or resource.owner != action.participant_id:
        return refuse(Outcome.DENIED, "no_permission")
    return Applied(
        Outcome.COMMITTED,
        effects=tuple(
            close_channel_effects(state, resource, "closed", action.participant_id)
        ),
    )


# Sharing


def _valid_right(context: RuleContext, resource: Resource, right: str) -> bool:
    if right in STANDARD_RIGHTS[resource.kind]:
        return True
    return resource.kind is ResourceKind.RECORD and right in context.customs


def _share(
    state: StateView, context: RuleContext, action: Action, resource: Resource
) -> Applied:
    arguments = _arguments(AccessArguments, action)
    if arguments is None:
        return refuse(Outcome.INVALID, "invalid_arguments")
    actor, target = action.participant_id, arguments.participant
    resource_id = resource.resource_id
    if target not in context.index:
        return refuse(Outcome.INVALID, "unknown_participant")
    if target == actor:
        return refuse(Outcome.INVALID, "share_self")
    if any(not _valid_right(context, resource, right) for right in arguments.rights):
        return refuse(Outcome.INVALID, "unknown_right")
    if not _active(state, actor, resource_id, SHARE):
        return refuse(Outcome.DENIED, "no_permission")
    rows = _Rows(state)
    effects: list[Effect] = []
    granted: list[str] = []
    for right in arguments.rights:
        own = state.row(actor, resource_id, right)
        if own is None or own.status is not RowStatus.ACTIVE:
            return refuse(Outcome.DENIED, "no_permission")
        if not state.in_ceiling(resource_id, target, right):
            return refuse(Outcome.DENIED, "outside_ceiling")
        if state.row(target, resource_id, right) is not None:
            continue
        effects.append(
            rows.new(
                target,
                resource_id,
                right,
                RowStatus.ACTIVE,
                Cause.SHARE,
                actor,
                own.row_id,
            )
        )
        granted.append(right)
    if not granted:
        return refuse(Outcome.INVALID, "already_granted")
    effects.append(
        _notice(
            target,
            "access_granted",
            resource=resource_id,
            rights=list[JsonValue](granted),
            by=str(actor),
        )
    )
    return Applied(Outcome.COMMITTED, effects=tuple(effects))


def _in_chain(state: StateView, row: AccessRow, actor: ParticipantId) -> bool:
    parent = row.parent_row
    seen: set[int] = set()
    while parent is not None and parent not in seen:
        seen.add(parent)
        ancestor = state.row_by_id(parent)
        if ancestor is None:
            return False
        if ancestor.holder == actor:
            return True
        parent = ancestor.parent_row
    return False


def _revoke(
    state: StateView, context: RuleContext, action: Action, resource: Resource
) -> Applied:
    arguments = _arguments(AccessArguments, action)
    if arguments is None:
        return refuse(Outcome.INVALID, "invalid_arguments")
    actor, target = action.participant_id, arguments.participant
    resource_id = resource.resource_id
    if target not in context.index:
        return refuse(Outcome.INVALID, "unknown_participant")
    if any(not _valid_right(context, resource, right) for right in arguments.rights):
        return refuse(Outcome.INVALID, "unknown_right")
    owner = resource.owner is not None and resource.owner == actor
    if resource.kind is ResourceKind.CHANNEL and READ in arguments.rights:
        rows = _open_rows(state, resource_id, target)
    else:
        rows = [
            row
            for right in arguments.rights
            if (row := state.row(target, resource_id, right)) is not None
        ]
    if not rows:
        return refuse(Outcome.INVALID, "not_granted")
    if not owner and not all(_in_chain(state, row, actor) for row in rows):
        return refuse(Outcome.DENIED, "no_permission")
    if resource.kind is ResourceKind.CHANNEL and READ in arguments.rights:
        return _remove_member(state, context, resource, actor, target, Cause.REVOKE)
    effects: list[Effect] = list(revoke_tree(state, rows, Cause.REVOKE))
    effects.extend(_cascade_notices(effects, target, resource_id, actor))
    effects.append(
        _notice(
            target,
            "access_revoked",
            resource=resource_id,
            rights=[row.right for row in rows],
            by=str(actor),
        )
    )
    return Applied(Outcome.COMMITTED, effects=tuple(effects))


# Workers


def _activate_worker(
    state: StateView, context: RuleContext, action: Action, factory: WorkerFactory
) -> Applied:
    arguments = _arguments(ActivateWorkerArguments, action)
    if arguments is None:
        return refuse(Outcome.INVALID, "invalid_arguments")
    actor = action.participant_id
    if not _active(state, actor, factory.factory_id, CREATE):
        return refuse(Outcome.DENIED, "no_permission")
    if arguments.worker not in {slot.participant_id for slot in factory.slots}:
        return refuse(Outcome.INVALID, "not_a_slot")
    if arguments.worker == actor:
        return refuse(Outcome.INVALID, "invalid_arguments")
    if arguments.lifetime_rounds > factory.max_lifetime_rounds:
        return refuse(Outcome.INVALID, "lifetime_limit")
    if state.open_worker(arguments.worker) is not None:
        return refuse(Outcome.EXHAUSTED, "slot_busy")
    pins: list[tuple[str, int]] = []
    for pin in arguments.documents:
        if pin.document_id not in factory.allowed_documents:
            return refuse(Outcome.INVALID, "document_not_allowed")
        if not _active(state, actor, pin.document_id, READ):
            return refuse(Outcome.DENIED, "no_permission")
        if state.version_value(pin.document_id, pin.version) is None:
            return refuse(Outcome.INVALID, "unknown_version")
        pins.append((pin.document_id, pin.version))
    charge = _scope_charge(
        context, state, factory.scope_id, {"live_workers": 1, "activations": 1}
    )
    if isinstance(charge, Applied):
        return charge
    activation_id = ActivationId(
        uuid5(context.spec.execution_id, f"{actor}:{action.action_id}:worker")
    )
    effective = state.round + 1
    effects: list[Effect] = [
        WorkerRequested(
            activation_id=activation_id,
            worker=arguments.worker,
            factory_id=factory.factory_id,
            parent=actor,
            parent_activation_id=state.participant(actor).activation_id,
            effective_round=effective,
            expires_round=effective + arguments.lifetime_rounds,
            documents=tuple(pins),
        )
    ]
    if charge is not None:
        effects.append(charge)
    return Applied(
        Outcome.COMMITTED,
        created=(str(activation_id),),
        details={
            "effective_round": effective,
            "expires_round": effective + arguments.lifetime_rounds,
        },
        effects=tuple(effects),
    )


type _Handler = Callable[[StateView, RuleContext, Action, Resource], Applied]
_RESOURCE_HANDLERS: dict[str, _Handler] = {
    "set_record": _set_record,
    "write_document": _change_document,
    "append_document": _change_document,
    "edit_document": _change_document,
    "send_message": _send_message,
    "invite": _invite,
    "respond_invitation": _respond,
    "join_channel": _join,
    "leave_channel": _leave,
    "remove_member": _remove,
    "close_channel": _close,
    "share": _share,
    "revoke": _revoke,
}


def apply(
    state: StateView,
    context: RuleContext,
    action: Action,
    *,
    run_custom: bool = True,
) -> Applied:
    """Apply one action and return its outcome and effects.

    Set `run_custom` to False to check a custom action without project code;
    its effect then carries value None, and the caller supplies the logged value.
    """
    resource = state.resource(action.target)
    if resource is None:
        return refuse(Outcome.DENIED, "unknown_target")
    if resource.closed is not None:
        return refuse(Outcome.DENIED, "closed")
    custom = context.customs.get(action.name)
    if custom is not None:
        if resource.kind is not ResourceKind.RECORD:
            return refuse(Outcome.INVALID, "wrong_target")
        return _custom(state, context, action, resource, custom, run_custom)
    definition = BUILTIN.get(action.name)
    if definition is None:
        return refuse(Outcome.INVALID, "unknown_action")
    if definition.name in {"share", "revoke"}:
        if resource.kind not in ACCESS_TARGETS:
            return refuse(Outcome.INVALID, "wrong_target")
    elif resource.kind is not definition.target:
        return refuse(Outcome.INVALID, "wrong_target")
    if definition.factory_kind is not None:
        factory = context.factories.get(resource.resource_id)
        if factory is None or factory.kind != definition.factory_kind:
            return refuse(Outcome.INVALID, "wrong_target")
        if isinstance(factory, DocumentFactory):
            return _create_document(state, context, action, factory)
        if isinstance(factory, ChannelFactory):
            return _create_channel(state, context, action, factory)
        return _activate_worker(state, context, action, factory)
    return _RESOURCE_HANDLERS[definition.name](state, context, action, resource)
