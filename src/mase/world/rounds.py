"""Derive the initial world and the changes that start each round."""

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Literal

from mase.schema_types import ParticipantId
from mase.schemas import AccessChange, ContextReset, ParticipationChange
from mase.world.access import CREATE, READ, WRITE, AccessRow, Cause, RowStatus, expand
from mase.world.effects import (
    AccessChanged,
    ChannelSettings,
    ContextCleared,
    DocumentChanged,
    Effect,
    NoticeIssued,
    ParticipantActive,
    RecordChanged,
    ResourceCreated,
    UsageCharged,
    WorkerActivated,
    WorkerClosed,
)
from mase.world.resources import (
    ChannelSpec,
    ResourceKind,
    WorkerFactory,
    WriteCheck,
)
from mase.world.rules import (
    RuleContext,
    change_row,
    close_channel_effects,
)
from mase.world.state import StateView, Worker

type Pairs = frozenset[tuple[ParticipantId, str]]
type Ceiling = dict[str, tuple[str, ...]]

_PUBLIC = {READ: ("@all",), WRITE: ("@all",)}


def _channel_access(
    context: RuleContext, channel: ChannelSpec
) -> tuple[Pairs, Ceiling]:
    """Return a declared channel's initial (holder, right) pairs and ceiling."""
    access = expand(context.index, channel.access)
    extra = _PUBLIC if channel.public else {}
    if channel.public:
        access |= expand(context.index, _PUBLIC)
    ceiling = context.index.ceiling(
        channel.access if channel.ceiling is None else channel.ceiling, extra
    )
    return access, ceiling


NOTES_NAME = "notes.md"


def notes_document_id(participant: ParticipantId) -> str:
    """Return the ID of a participant's private notes document."""
    return f"notes:{participant}"


def initial_effects(context: RuleContext) -> list[Effect]:
    """Return the effects that create the declared world, in a fixed order."""
    spec = context.spec
    effects: list[Effect] = []
    grants: list[tuple[str, Pairs]] = []
    index = context.index
    for record in spec.records:
        access = expand(index, record.access)
        effects.append(
            ResourceCreated(
                resource_id=record.record_id,
                resource_kind=ResourceKind.RECORD,
                name=record.name or record.record_id,
                namespace=None,
                owner=None,
                factory_id=None,
                write_check=record.write_check,
                ceiling=index.ceiling(
                    record.access if record.ceiling is None else record.ceiling
                ),
            )
        )
        effects.append(
            RecordChanged(resource_id=record.record_id, version=0, value=record.value)
        )
        grants.append((record.record_id, access))
    for document in spec.documents:
        access = expand(index, document.access)
        effects.append(
            ResourceCreated(
                resource_id=document.document_id,
                resource_kind=ResourceKind.DOCUMENT,
                name=document.name,
                namespace=None,
                owner=None,
                factory_id=None,
                write_check=document.write_check,
                media_type=document.media_type,
                ceiling=index.ceiling(
                    document.access if document.ceiling is None else document.ceiling
                ),
            )
        )
        effects.append(
            DocumentChanged(
                resource_id=document.document_id,
                version=0,
                change="create",
                text=document.text,
            )
        )
        grants.append((document.document_id, access))
    if spec.view.private_notes:
        # Each participant gets an ordinary private document for notes.
        for participant in index.order:
            document_id = notes_document_id(participant)
            pairs = frozenset({(participant, READ), (participant, WRITE)})
            own = (str(participant),)
            effects.append(
                ResourceCreated(
                    resource_id=document_id,
                    resource_kind=ResourceKind.DOCUMENT,
                    name=NOTES_NAME,
                    namespace=participant,
                    owner=None,
                    factory_id=None,
                    write_check=WriteCheck.VERSION,
                    media_type="text/markdown",
                    ceiling={READ: own, WRITE: own},
                )
            )
            effects.append(
                DocumentChanged(
                    resource_id=document_id, version=0, change="create", text=""
                )
            )
            grants.append((document_id, pairs))
    for channel in spec.channels:
        access, ceiling = _channel_access(context, channel)
        effects.append(
            ResourceCreated(
                resource_id=channel.channel_id,
                resource_kind=ResourceKind.CHANNEL,
                name=channel.name or channel.channel_id,
                namespace=None,
                owner=None,
                factory_id=None,
                write_check=WriteCheck.NONE,
                channel=ChannelSettings(
                    join_mode=channel.join_mode,
                    max_members=channel.max_members,
                    history_for_newcomers=channel.history_for_newcomers,
                    allow_leave=channel.allow_leave,
                    max_messages_per_round=channel.max_messages_per_round,
                    message_form=channel.message_form,
                    body_schema=channel.body_schema,
                    keep_rounds=channel.keep_rounds,
                ),
                ceiling=ceiling,
            )
        )
        grants.append((channel.channel_id, access))
    for factory in spec.factories:
        access = expand(index, factory.access)
        effects.append(
            ResourceCreated(
                resource_id=factory.factory_id,
                resource_kind=ResourceKind.FACTORY,
                name=factory.name or factory.factory_id,
                namespace=None,
                owner=None,
                factory_id=None,
                write_check=WriteCheck.NONE,
                ceiling=index.ceiling(factory.access),
            )
        )
        grants.append((factory.factory_id, access))
    row_id = 1
    for resource_id, access in grants:
        for holder, right in sorted(
            access, key=lambda item: (index.position(item[0]), item[1])
        ):
            effects.append(
                AccessChanged(
                    row_id=row_id,
                    holder=holder,
                    resource_id=resource_id,
                    right=right,
                    from_status=None,
                    to_status=RowStatus.ACTIVE,
                    cause=Cause.SPEC,
                )
            )
            row_id += 1
    return effects


def _close_worker(
    state: StateView,
    context: RuleContext,
    worker: Worker,
    reason: Literal["expired", "revoked", "parent_closed"],
    closed: set[str],
) -> list[Effect]:
    """Close a worker and every open worker that it started, depth first."""
    if str(worker.activation_id) in closed:
        return []
    closed.add(str(worker.activation_id))
    effects: list[Effect] = [
        WorkerClosed(
            activation_id=worker.activation_id,
            worker=worker.worker,
            reason=reason,
        )
    ]
    if worker.activated:
        effects.append(ParticipantActive(participant=worker.worker, active=False))
        effects.append(
            NoticeIssued(
                recipient=worker.parent,
                notice="worker_ended",
                fields={"worker": str(worker.worker), "reason": reason},
            )
        )
    factory = context.factories[worker.factory_id]
    if factory.scope_id is not None:
        effects.append(
            UsageCharged(scope_id=factory.scope_id, counters={"live_workers": -1})
        )
    for child in state.workers():
        if child.parent_activation_id == worker.activation_id:
            effects.extend(
                _close_worker(state, context, child, "parent_closed", closed)
            )
    return effects


@dataclass(slots=True)
class _ScheduledAccess:
    """Read scheduled access changes through a sparse overlay."""

    state: StateView
    next_row: int
    changed: dict[int, AccessRow] = field(default_factory=dict[int, AccessRow])
    opened: dict[tuple[ParticipantId, str, str], AccessRow | None] = field(
        default_factory=dict[tuple[ParticipantId, str, str], AccessRow | None]
    )

    def row(self, holder: ParticipantId, resource: str, right: str) -> AccessRow | None:
        key = (holder, resource, right)
        return self.opened[key] if key in self.opened else self.state.row(*key)

    def apply(self, effect: AccessChanged) -> None:
        previous = self.changed.get(effect.row_id)
        if previous is None:
            previous = self.state.row_by_id(effect.row_id)
        row = (
            AccessRow(
                row_id=effect.row_id,
                holder=effect.holder,
                resource_id=effect.resource_id,
                right=effect.right,
                status=effect.to_status,
                grantor=effect.grantor,
                parent_row=effect.parent_row,
                round=self.state.round,
                cause=effect.cause,
            )
            if effect.from_status is None
            else replace(previous, status=effect.to_status, cause=effect.cause)
            if previous is not None
            else None
        )
        assert row is not None
        self.changed[row.row_id] = row
        self.opened[(row.holder, row.resource_id, row.right)] = (
            None if row.status is RowStatus.REVOKED else row
        )

    def change(self, holder: ParticipantId, change: AccessChange) -> list[Effect]:
        effects: list[Effect] = []
        for right in change.rights:
            row = self.row(holder, change.resource_id, right)
            group: list[AccessChanged] = []
            if change.active:
                if row is None:
                    group.append(
                        AccessChanged(
                            row_id=self.next_row,
                            holder=holder,
                            resource_id=change.resource_id,
                            right=right,
                            from_status=None,
                            to_status=RowStatus.ACTIVE,
                            cause=Cause.INTERVENTION,
                        )
                    )
                    self.next_row += 1
                elif row.status is RowStatus.PENDING:
                    group.append(change_row(row, RowStatus.ACTIVE, Cause.INTERVENTION))
            elif row is not None:
                pending = [row]
                seen: set[int] = set()
                for ancestor in pending:
                    current = self.changed.get(ancestor.row_id, ancestor)
                    if current.row_id in seen or current.status is RowStatus.REVOKED:
                        continue
                    seen.add(current.row_id)
                    group.append(
                        change_row(
                            current,
                            RowStatus.REVOKED,
                            Cause.INTERVENTION
                            if current.row_id == row.row_id
                            else Cause.CASCADE,
                        )
                    )
                    pending.extend(self.state.children(current.row_id))
            for effect in group:
                self.apply(effect)
            effects.extend(group)
        return effects


def round_effects(
    state: StateView, context: RuleContext, new_round: int
) -> list[Effect]:
    """Return the changes that start `new_round`, in their application order.

    The caller applies each group before it derives the next one: scheduled
    interventions, then worker expiry and activation, then channel expiry. The
    state view must already report `new_round`.
    """
    effects: list[Effect] = []
    access = _ScheduledAccess(state, state.next_row_id())
    # A change that names several participants applies to each of them in
    # declaration order, as separate changes in that order would.
    for change, targets in context.interventions_by_round.get(new_round, ()):
        for participant in targets:
            if isinstance(change, ContextReset):
                effects.append(
                    ContextCleared(
                        participant=participant, replace_shown=True, shown=change.shown
                    )
                )
            elif isinstance(change, ParticipationChange):
                effects.append(
                    ParticipantActive(participant=participant, active=change.active)
                )
            else:
                effects.extend(access.change(participant, change))
    return effects


def revoked_parents(
    state: StateView, context: RuleContext, new_round: int
) -> list[Effect]:
    """Close workers whose parent no longer holds `create` on the factory."""
    del new_round
    effects: list[Effect] = []
    closed: set[str] = set()
    for worker in state.workers():
        row = state.row(worker.parent, worker.factory_id, CREATE)
        if row is None or row.status is not RowStatus.ACTIVE:
            effects.extend(_close_worker(state, context, worker, "revoked", closed))
    return effects


def worker_effects(
    state: StateView, context: RuleContext, new_round: int
) -> list[Effect]:
    """Expire workers at their end round and start requested workers."""
    effects: list[Effect] = []
    closed: set[str] = set()
    for worker in state.workers():
        if worker.activated and worker.expires_round <= new_round:
            effects.extend(_close_worker(state, context, worker, "expired", closed))
    for worker in state.workers():
        if (
            worker.activated
            or str(worker.activation_id) in closed
            or worker.effective_round != new_round
        ):
            continue
        parent_open = worker.parent_activation_id is None or any(
            item.activation_id == worker.parent_activation_id
            for item in state.workers()
            if str(item.activation_id) not in closed
        )
        if not parent_open:
            effects.extend(
                _close_worker(state, context, worker, "parent_closed", closed)
            )
            continue
        factory = context.factories[worker.factory_id]
        assert isinstance(factory, WorkerFactory)
        effects.extend(
            (
                WorkerActivated(
                    activation_id=worker.activation_id, worker=worker.worker
                ),
                ParticipantActive(participant=worker.worker, active=True),
                ContextCleared(participant=worker.worker),
                NoticeIssued(
                    recipient=worker.worker,
                    notice="worker_started",
                    fields={
                        "by": str(worker.parent),
                        "ends_round": worker.expires_round,
                        "documents": [
                            [document, version]
                            for document, version in worker.documents
                        ],
                    },
                ),
                NoticeIssued(
                    recipient=worker.parent,
                    notice="worker_started",
                    fields={
                        "worker": str(worker.worker),
                        "ends_round": worker.expires_round,
                    },
                ),
            )
        )
    return effects


def expiry_effects(
    state: StateView, context: RuleContext, new_round: int
) -> list[Effect]:
    """Close channels whose lifetime ends at the start of `new_round`."""
    del context
    effects: list[Effect] = []
    for channel_id in state.expiring_channel_ids(new_round):
        resource = state.resource(channel_id)
        assert resource is not None
        effects.extend(close_channel_effects(state, resource, "expired", None))
    return effects


type RoundStep = Callable[[StateView, RuleContext, int], list[Effect]]
# Each step reads the state that the previous steps produced.
ROUND_STEPS: tuple[RoundStep, ...] = (
    round_effects,
    revoked_parents,
    worker_effects,
    expiry_effects,
)
