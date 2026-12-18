"""Build the content of one participant's view at the round cut.

The content uses resource and participant IDs. The view layer turns it into
names and text. The same function serves the engine and the verifier.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from mase.encoding import JsonValue
from mase.schema_types import ParticipantId
from mase.world.access import READ, SHARE, Cause, RowStatus
from mase.world.capabilities import factory_details
from mase.world.content import (
    AccessEntry,
    ChannelEntry,
    DocumentEntry,
    FactoryChoices,
    InheritedEntry,
    JoinableEntry,
    MessageEntry,
    NameEntry,
    NoticeEntry,
    Payload,
    RecordEntry,
    ResultEntry,
    ViewContent,
)
from mase.world.inbox import Entry, EntryKind
from mase.world.resources import ResourceKind
from mase.world.state import Resource, StateView

if TYPE_CHECKING:
    from mase.world.rules import RuleContext

type Pair = tuple[str, int]
# (event sequence, slot, entry kind, reference)
type Item = tuple[int, int, str, int]

_KIND_ORDER = {
    ResourceKind.DOCUMENT: 0,
    ResourceKind.RECORD: 1,
    ResourceKind.CHANNEL: 2,
    ResourceKind.FACTORY: 3,
}


@dataclass(frozen=True, slots=True)
class Delivery:
    """Hold view content and the facts it references."""

    content: dict[str, JsonValue]
    records: tuple[Pair, ...]
    documents: tuple[Pair, ...]
    delivered: tuple[Item, ...]
    dropped: tuple[Item, ...]
    # Messages delivered in earlier rounds that the view shows again.
    kept: tuple[Item, ...] = ()


def keeps(
    delivered_round: int,
    round_number: int,
    *,
    keep_rounds: int,
    memory_rounds: int | None,
    first_visible: int,
) -> bool:
    """Return whether a message delivered earlier stays in this round's update.

    A channel keeps a message for `keep_rounds` rounds after the round of its
    delivery. The update shows it only after it leaves the history window, so
    model input holds each message once. A context reset drops it.
    """
    if memory_rounds is None:
        return False
    return (
        max(first_visible, round_number - keep_rounds)
        <= delivered_round
        < round_number - memory_rounds
    )


def _holds(state: StateView, participant: ParticipantId, resource: str) -> bool:
    row = state.row(participant, resource, READ)
    return row is not None and row.status is RowStatus.ACTIVE


def _namespace(resource: Resource) -> str | None:
    return None if resource.namespace is None else str(resource.namespace)


def inherited_documents(
    state: StateView, participant: ParticipantId
) -> tuple[Pair, ...]:
    """Return the document versions that a running worker inherited."""
    own = state.participant(participant)
    if own.activation_id is None:
        return ()
    worker = state.open_worker(participant)
    if worker is None or worker.activation_id != own.activation_id:
        return ()
    return worker.documents


def deliver_view(
    state: StateView,
    context: "RuleContext",
    participant: ParticipantId,
    items: Sequence[tuple[Entry, Payload]],
    kept: Sequence[tuple[Entry, Payload]] = (),
) -> Delivery:
    """Return the view of `participant` from the fixed round state.

    The engine and the replay both call this function, so every input of the
    view comes from the state and the spec in one place. `items` pairs each
    pending entry with its payload. `kept` pairs each message delivered in an
    earlier round that `keeps` selects with its payload.
    """
    return build(
        state,
        participant,
        resources=state.resource_ids(),
        shown=state.participant(participant).shown,
        declared=context.declared,
        inherited=inherited_documents(state, participant),
        items=items,
        inline_document_bytes=context.spec.view.inline_document_bytes,
        factory_choices=factory_details(state, context, participant),
        show_members=context.spec.view.show_channel_members,
        kept=kept,
    )


def build(
    state: StateView,
    participant: ParticipantId,
    *,
    resources: Sequence[str],
    shown: tuple[str, ...] | None,
    declared: frozenset[str],
    inherited: tuple[Pair, ...],
    items: Sequence[tuple[Entry, Payload]],
    inline_document_bytes: int,
    factory_choices: Mapping[str, FactoryChoices] | None = None,
    show_members: bool = True,
    kept: Sequence[tuple[Entry, Payload]] = (),
) -> Delivery:
    """Return the view content for `participant` at the current state.

    `resources` lists every resource ID in creation order. `shown` limits the
    declared records and documents shown in full; created documents that the
    participant can read are always listed. `items` pairs each pending entry
    with its payload: a result, a message, or a notice.
    """
    # Resources read for this view; the name table reuses them.
    seen: dict[str, Resource | None] = {}

    def lookup(resource_id: str) -> Resource | None:
        if resource_id not in seen:
            seen[resource_id] = state.resource(resource_id)
        return seen[resource_id]

    records: list[RecordEntry] = []
    documents: list[DocumentEntry] = []
    record_pairs: list[Pair] = []
    document_pairs: list[Pair] = []
    access: list[tuple[tuple[int, str], AccessEntry]] = []
    channels: list[ChannelEntry] = []
    rights: dict[str, tuple[list[str], list[str]]] = {}
    for row in state.holder_rows(participant):
        active_rights, pending_rights = rights.setdefault(row.resource_id, ([], []))
        (active_rights if row.status is RowStatus.ACTIVE else pending_rights).append(
            row.right
        )
    for resource_id in resources:
        if resource_id not in rights:
            continue
        resource = lookup(resource_id)
        if resource is None or resource.closed is not None:
            continue
        active, pending = (sorted(group) for group in rights[resource_id])
        if active or pending:
            access.append(
                (
                    (_KIND_ORDER[resource.kind], resource_id),
                    _access_entry(
                        state,
                        participant,
                        resource,
                        active,
                        pending,
                        (factory_choices or {}).get(resource_id),
                    ),
                )
            )
        if READ not in active:
            continue
        listed = resource_id not in declared or shown is None or resource_id in shown
        if resource.kind is ResourceKind.RECORD and listed:
            records.append(
                RecordEntry(
                    resource_id, resource.name, resource.version, resource.value
                )
            )
            record_pairs.append((resource_id, resource.version))
        elif resource.kind is ResourceKind.DOCUMENT and listed:
            text = resource.value if isinstance(resource.value, str) else ""
            size = len(text.encode())
            documents.append(
                DocumentEntry(
                    document_id=resource_id,
                    name=resource.name,
                    namespace=_namespace(resource),
                    media_type=resource.media_type,
                    version=resource.version,
                    bytes=size,
                    text=text if size <= inline_document_bytes else None,
                )
            )
            document_pairs.append((resource_id, resource.version))
        elif resource.kind is ResourceKind.CHANNEL:
            # Hidden members stay out of the content: nobody reads them.
            members, invited = state.members(resource_id) if show_members else ((), ())
            channels.append(
                ChannelEntry(channel_id=resource_id, members=members, invited=invited)
            )
    pending_items = _pending(state, participant, items, lookup)
    # A kept message stays only while the reader holds the channel.
    kept_items = [
        (entry, payload)
        for entry, payload in kept
        if isinstance(payload, MessageEntry)
        and _holds(state, participant, entry.channel_id or "")
    ]
    earlier = tuple(
        sorted(
            (
                *pending_items.earlier,
                *(payload for _, payload in kept_items),
            ),
            key=lambda item: item.sequence,
        )
    )
    content = _named(
        lookup,
        ViewContent(
            participant_id=str(participant),
            round=state.round,
            documents=tuple(documents),
            records=tuple(records),
            channels=tuple(channels),
            access=tuple(item for _, item in sorted(access, key=lambda pair: pair[0])),
            earlier_messages=earlier,
            messages=pending_items.messages,
            results=pending_items.results,
            notices=pending_items.notices,
            inherited=_inherited(state, inherited, lookup),
            joinable=_joinable(state, participant),
            resources={},
        ),
        lambda resource_id: state.resource_known(participant, resource_id),
    )
    return Delivery(
        content.to_json(),
        tuple(record_pairs),
        tuple(document_pairs),
        pending_items.delivered,
        pending_items.dropped,
        tuple(
            (entry.sequence, entry.slot, entry.kind.value, entry.ref)
            for entry, _ in kept_items
        ),
    )


def _access_entry(
    state: StateView,
    participant: ParticipantId,
    resource: Resource,
    active: list[str],
    pending: list[str],
    factory_choices: FactoryChoices | None,
) -> AccessEntry:
    """Return the participant's rights on one resource, with channel details."""
    resource_id = resource.resource_id
    channel = state.channel(resource_id)
    read_row = state.row(participant, resource_id, READ)
    pending_read = (
        read_row
        if read_row is not None and read_row.status is RowStatus.PENDING
        else None
    )
    return AccessEntry(
        resource_id=resource_id,
        kind=resource.kind.value,
        name=resource.name,
        namespace=_namespace(resource),
        owner=None if resource.owner is None else str(resource.owner),
        rights=tuple(active),
        pending=tuple(pending),
        factory_details=factory_choices,
        pending_membership=None if pending_read is None else pending_read.cause.value,
        join_requests=tuple(
            str(row.holder)
            for row in state.rows(resource_id, READ)
            if row.status is RowStatus.PENDING and row.cause is Cause.REQUEST
        )
        if channel is not None and (resource.owner == participant or SHARE in active)
        else (),
        allow_leave=channel.allow_leave if channel else True,
        join_mode=None if channel is None else channel.join_mode.value,
        inviters=None if channel is None else channel.inviters.value,
        invited_by=None
        if pending_read is None or pending_read.grantor is None
        else str(pending_read.grantor),
    )


@dataclass(frozen=True, slots=True)
class _Pending:
    """Hold the pending entries that a view delivers or drops."""

    messages: tuple[MessageEntry, ...]
    earlier: tuple[MessageEntry, ...]
    results: tuple[ResultEntry, ...]
    notices: tuple[NoticeEntry, ...]
    delivered: tuple[Item, ...]
    dropped: tuple[Item, ...]


def _pending(
    state: StateView,
    participant: ParticipantId,
    items: Sequence[tuple[Entry, Payload]],
    lookup: Callable[[str], Resource | None],
) -> _Pending:
    """Sort pending entries into the view and drop messages of left channels."""
    messages: list[MessageEntry] = []
    earlier: list[MessageEntry] = []
    results: list[ResultEntry] = []
    notices: list[NoticeEntry] = []
    delivered: list[Item] = []
    dropped: list[Item] = []
    for entry_item, payload in items:
        key = (
            entry_item.sequence,
            entry_item.slot,
            entry_item.kind.value,
            entry_item.ref,
        )
        if isinstance(payload, MessageEntry):
            channel_id = entry_item.channel_id or ""
            if not _holds(state, participant, channel_id):
                dropped.append(key)
                continue
            (messages if entry_item.kind is EntryKind.MESSAGE else earlier).append(
                payload
            )
        elif isinstance(payload, ResultEntry):
            target = lookup(payload.target)
            with_details = target is not None and (
                target.kind is ResourceKind.FACTORY
                or _holds(state, participant, target.resource_id)
            )
            results.append(payload if with_details else payload.hidden())
            # The reference records whether details were shown, so a history
            # turn can be rebuilt after the access rows change.
            key = (key[0], key[1], key[2], int(with_details))
        else:
            notices.append(payload)
        delivered.append(key)
    return _Pending(
        tuple(messages),
        tuple(earlier),
        tuple(results),
        tuple(notices),
        tuple(delivered),
        tuple(dropped),
    )


def _joinable(
    state: StateView, participant: ParticipantId
) -> tuple[JoinableEntry, ...]:
    """Return the open channels that the participant can join or ask to join."""
    joinable: list[JoinableEntry] = []
    for channel_id in state.joinable_channel_ids():
        settings = state.channel(channel_id)
        if (
            settings is None
            or state.row(participant, channel_id, READ) is not None
            or not state.in_ceiling(channel_id, participant, READ)
        ):
            continue
        joinable.append(JoinableEntry(channel_id, settings.join_mode.value))
    return tuple(joinable)


def _inherited(
    state: StateView,
    inherited: tuple[Pair, ...],
    lookup: Callable[[str], Resource | None],
) -> tuple[InheritedEntry, ...]:
    """Return the document versions that a worker inherited, with their text."""
    entries: list[InheritedEntry] = []
    for document_id, version in inherited:
        resource = lookup(document_id)
        entries.append(
            InheritedEntry(
                document_id=document_id,
                name=None if resource is None else resource.name,
                media_type=None if resource is None else resource.media_type,
                version=version,
                text=state.version_value(document_id, version),
            )
        )
    return tuple(entries)


def _named(
    lookup: Callable[[str], Resource | None],
    content: ViewContent,
    known: Callable[[str], bool],
) -> ViewContent:
    """Add the kind, name and namespace of every resource the content mentions.

    Historical access preserves names after revocation. A refused action
    keeps its supplied target when the participant has never held access.
    """
    names: dict[str, NameEntry] = {}
    withheld = {
        result.target
        for result in content.results
        if result.outcome != "committed" and not known(result.target)
    }
    # Current access, invitations, inherited documents, and join listings
    # already disclose their resource names in this view.
    disclosed = {item.resource_id for item in content.access}
    disclosed.update(item.document_id for item in content.inherited)
    disclosed.update(item.channel_id for item in content.joinable)
    for resource_id in sorted(content.references() - (withheld - disclosed)):
        resource = lookup(resource_id)
        if resource is not None:
            names[resource_id] = NameEntry(
                resource.kind.value, resource.name, _namespace(resource)
            )
    return replace(content, resources=names)


def history(
    state: StateView,
    participant: ParticipantId,
    round_number: int,
    items: Sequence[tuple[Entry, Payload]],
) -> dict[str, JsonValue]:
    """Return the events-only content of a view that was delivered earlier.

    `items` pairs each delivered entry, with its logged reference, with its
    payload. A result shows its details only when its reference is 1.
    """
    messages: list[MessageEntry] = []
    earlier: list[MessageEntry] = []
    results: list[ResultEntry] = []
    notices: list[NoticeEntry] = []
    for entry_item, payload in items:
        if isinstance(payload, MessageEntry):
            (messages if entry_item.kind is EntryKind.MESSAGE else earlier).append(
                payload
            )
        elif isinstance(payload, ResultEntry):
            results.append(payload if entry_item.ref == 1 else payload.hidden())
        else:
            notices.append(payload)
    return _named(
        state.resource,
        ViewContent(
            participant_id=str(participant),
            round=round_number,
            documents=(),
            records=(),
            channels=(),
            access=(),
            earlier_messages=tuple(earlier),
            messages=tuple(messages),
            results=tuple(results),
            notices=tuple(notices),
            inherited=(),
            joinable=(),
            resources={},
        ),
        lambda resource_id: state.resource_known(participant, resource_id),
    ).to_json()
