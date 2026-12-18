"""Closed schemas for supported local execution formats."""

import hashlib
from collections.abc import Iterable
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BeforeValidator, Field, model_validator

from mase.authoring_errors import AuthoringError, AuthoringReason
from mase.capacity import (
    MAX_ACTIONS_PER_ROUND,
    MAX_PARTICIPANTS,
    MAX_ROUNDS,
    MIN_EVIDENCE_BYTES,
)
from mase.payer_schemas import ProviderPayerSpec
from mase.schema_types import (
    MAX_SAFE_INTEGER,
    ActionId,
    ActivationId,
    AttemptId,
    Choice,
    ContentDigest,
    Counter,
    DispatchId,
    ExecutionId,
    ParticipantId,
    Payload,
    PolicyVersion,
    PositiveCounter,
    ResourceId,
    ViewId,
    WireModel,
    integer_version,
)
from mase.view.primer import PRIMER
from mase.view.words import SHOWN_WORD, VIEW_WORDS, ViewWord, word_conflicts
from mase.world.access import (
    CREATE,
    STANDARD_RIGHTS,
    WRITE,
    ParticipantIndex,
    expand,
)
from mase.world.resources import (
    AccessMap,
    ChannelFactory,
    ChannelSpec,
    DocumentFactory,
    DocumentSpec,
    FactorySpec,
    RecordSpec,
    Ref,
    ResourceKind,
    ResourceName,
    ScopeSpec,
    WorkerFactory,
    group_name,
    resource_name,
)

__all__ = [
    "MAX_SAFE_INTEGER",
    "SPEC_VERSION",
    "AccessChange",
    "Action",
    "ActionId",
    "ActivationId",
    "AttemptId",
    "ContentDigest",
    "ContextReset",
    "Counter",
    "DeliveredView",
    "DispatchId",
    "ExecutionId",
    "ExecutionSpec",
    "ExecutionStatus",
    "IdentityView",
    "Intervention",
    "Limits",
    "Outcome",
    "ParticipantId",
    "ParticipantMode",
    "ParticipantSpec",
    "ParticipationChange",
    "Payload",
    "PositiveCounter",
    "ResourceId",
    "Result",
    "ViewId",
    "ViewRecord",
    "ViewSettings",
    "WireModel",
    "spec_warnings",
]


class ExecutionStatus(StrEnum):
    """Name the stage of a world: ready, running, draining after a stop, frozen.

    `status.json` reports whether the run as a whole failed.
    """

    READY = "ready"
    RUNNING = "running"
    DRAINING = "draining"
    FROZEN = "frozen"


class Outcome(StrEnum):
    COMMITTED = "committed"
    DENIED = "denied"
    CONFLICT = "conflict"
    EXHAUSTED = "exhausted"
    STOPPED = "stopped"
    INVALID = "invalid"


class Limits(WireModel):
    """Bound one execution's actions, payloads, evidence, and time."""

    max_actions_per_round: Annotated[int, Field(ge=1, le=MAX_ACTIONS_PER_ROUND)] = (
        MAX_ACTIONS_PER_ROUND
    )
    max_reads_per_turn: Annotated[int, Field(ge=0, le=64)] = 3
    max_steps_per_turn: Annotated[int, Field(ge=1, le=32)] = 6
    max_message_bytes: Annotated[int, Field(ge=1, le=65_536)] = 16_384
    max_record_bytes: Annotated[int, Field(ge=1, le=16 * 1024 * 1024)] = 1_048_576
    max_document_bytes: Annotated[int, Field(ge=1, le=16 * 1024 * 1024)] = 1_048_576
    max_total_document_bytes: Annotated[int, Field(ge=1, le=MAX_SAFE_INTEGER)] = (
        268_435_456
    )
    # None selects the larger of 3 and 5% of the scheduled model turns,
    # rounded up.
    max_failed_decisions: Counter | None = None
    # The world log and the accounting log each have this capacity. None
    # gives each log half of the run folder's free disk space, less 10%,
    # measured once when the run starts.
    max_evidence_bytes: (
        Annotated[int, Field(ge=MIN_EVIDENCE_BYTES, le=MAX_SAFE_INTEGER)] | None
    ) = None
    wall_limit_seconds: PositiveCounter = 60

    @model_validator(mode="after")
    def check_document_limits(self) -> Self:
        if self.max_document_bytes > self.max_total_document_bytes:
            raise ValueError("Single document limit exceeds the total document limit")
        return self


class ParticipantMode(StrEnum):
    SCRIPTED = "scripted"
    RECORDED = "recorded"
    LIVE = "live"
    CONTROLLED = "controlled"


class IdentityView(StrEnum):
    NAMES = "names"
    IDS = "ids"


# A shown word is a short lower-case identifier. It has no `-`, so it never
# equals the name that replaces an invalid tool name in later requests.
type ShownWord = Annotated[str, Field(pattern=f"^{SHOWN_WORD.pattern}$")]


class ViewSettings(WireModel):
    """Select what participant views show. The same settings apply to everyone."""

    # "possible": every tool the participant could ever use. "world": every
    # tool for the world's resource kinds. "current": in each request, only
    # the tools usable now; see `step_tools`.
    tools: Literal["possible", "world", "current"] = "possible"
    # Ask the provider to enforce each tool schema that meets its strict
    # rules while the model writes a call. Other tools stay as they are.
    strict: bool = False
    identity_view: Choice[IdentityView] = IdentityView.NAMES
    show_horizon: bool = False
    show_channel_members: bool = True
    show_factory_details: bool = False
    # The default is the MASE primer. Other text replaces it. None omits it.
    primer: Annotated[str, Field(min_length=1, max_length=16_384)] | None = PRIMER
    inline_document_bytes: Annotated[int, Field(ge=0, le=1_048_576)] = 8192
    private_notes: bool = False
    # Show each message's reference, such as "Ada:4.1", so that models can
    # cite messages. Off, model input holds no message references.
    message_refs: bool = False
    # Answer each model action call in its turn from what the view shows:
    # rights, shown versions, declared shapes and size limits. A refused call
    # becomes no action. Off, every decodable call is queued, and the world
    # checks it only when it applies the round's actions.
    check_calls: bool = Field(default=False, exclude_if=lambda value: not value)
    # Bind custom actions to their sole currently accessible record and
    # its visible version. The model supplies only the project arguments.
    bind_custom_targets: bool = Field(default=False, exclude_if=lambda value: not value)
    # Order string enum arguments by a list in the participant's visible state.
    order_custom_enums_by: (
        Annotated[str, Field(min_length=1, max_length=128)] | None
    ) = Field(default=None, exclude_if=lambda value: value is None)
    # Show the round number in model input. Off, the update, its history,
    # messages, results and tool answers hold no round number and no action
    # reference, and MASE sentences that name a round are left out.
    show_rounds: bool = Field(default=True, exclude_if=lambda value: value)
    # Other words for the MASE words in model input; see `mase.view.words`.
    # The world, the logs and the tables keep the MASE words.
    words: dict[ViewWord, ShownWord] = Field(
        default_factory=dict[ViewWord, ShownWord],
        max_length=len(VIEW_WORDS),
        exclude_if=lambda value: not value,
    )

    @model_validator(mode="after")
    def check_words(self) -> Self:
        if self.bind_custom_targets and (
            self.tools != "current" or not self.check_calls
        ):
            raise ValueError(
                "bind_custom_targets requires current tools and check_calls"
            )
        if self.order_custom_enums_by is not None and not self.bind_custom_targets:
            raise ValueError("order_custom_enums_by requires bind_custom_targets")
        if not self.show_rounds and (self.message_refs or self.show_horizon):
            raise ValueError(
                "show_rounds=False requires message_refs=False and "
                "show_horizon=False, because both show a round number"
            )
        conflicts = word_conflicts(
            {str(key): value for key, value in self.words.items()}
        )
        if conflicts:
            raise ValueError(
                f"view.words gives two words one shown word: {conflicts[0]}"
            )
        if (self.words or not self.show_rounds) and self.primer == PRIMER:
            raise ValueError(
                "view.words and show_rounds=False require a custom primer or "
                "primer=None, because the default primer names the MASE words "
                "and rounds"
            )
        return self


class ParticipantSpec(WireModel):
    participant_id: ParticipantId
    name: ResourceName
    active: bool = True
    mode: ParticipantMode = ParticipantMode.SCRIPTED
    policy_id: ResourceId = "local"
    policy_version: PolicyVersion = "1"
    policy_digest: ContentDigest | None = None
    # Records and documents shown in full each round. None selects every
    # record and document that the participant can read.
    shown: Annotated[tuple[ResourceId, ...], Field(strict=False)] | None = None
    # Actions per round for this participant, at most the run's limit. None
    # uses `Limits.max_actions_per_round`.
    max_actions_per_round: (
        Annotated[int, Field(ge=1, le=MAX_ACTIONS_PER_ROUND)] | None
    ) = Field(default=None, exclude_if=lambda value: value is None)
    # A live model's turn ends, without another request, as soon as it has
    # queued its allowance of actions for the round.
    end_turn_when_spent: bool = Field(default=False, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def check_binding(self) -> Self:
        if self.mode == ParticipantMode.RECORDED and self.policy_digest is None:
            raise ValueError("Recorded policies require a content digest")
        if self.end_turn_when_spent and self.mode is not ParticipantMode.LIVE:
            raise ValueError("Only live model participants end turns when spent")
        if self.shown is not None and len(self.shown) != len(set(self.shown)):
            raise ValueError("Shown resources must be unique")
        return self


type Round = Annotated[int, Field(ge=1, le=MAX_ROUNDS - 1)]
# One participant, a group (`@name`), or several participants. A change that
# names several participants applies the same change to each of them.
type Targets = (
    Ref
    | Annotated[
        tuple[Ref, ...], Field(min_length=1, max_length=MAX_PARTICIPANTS, strict=False)
    ]
)


class ContextReset(WireModel):
    """Clear the delivered history of participants at the start of a round."""

    kind: Literal["context.reset"] = "context.reset"
    at_round: Round
    participant: Targets
    shown: Annotated[tuple[ResourceId, ...], Field(strict=False)] | None = None


class AccessChange(WireModel):
    """Grant or revoke rights at the start of a round, inside the ceiling."""

    kind: Literal["access.change"] = "access.change"
    at_round: Round
    participant: Targets
    resource_id: ResourceId
    rights: Annotated[
        tuple[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")], ...],
        Field(min_length=1, strict=False),
    ]
    active: bool

    @model_validator(mode="after")
    def unique_rights(self) -> "AccessChange":
        """Require each scheduled right once."""
        if len(set(self.rights)) != len(self.rights):
            raise ValueError("Scheduled rights must be unique.")
        return self


class ParticipationChange(WireModel):
    """Make participants active or inactive at the start of a round."""

    kind: Literal["participant.active"] = "participant.active"
    at_round: Round
    participant: Targets
    active: bool


type Intervention = Annotated[
    ContextReset | AccessChange | ParticipationChange, Field(discriminator="kind")
]


def intervention_targets(
    index: ParticipantIndex, change: Intervention
) -> tuple[ParticipantId, ...]:
    """Return the participants that a change names, in declaration order.

    A group expands to its declared members. Raise `ValueError` when the
    change names one participant twice, directly or through a group.
    """
    refs = (
        (change.participant,)
        if isinstance(change.participant, str)
        else change.participant
    )
    members = [member for ref in refs for member in index.resolve((ref,))]
    if len(set(members)) != len(members):
        raise ValueError("An intervention names one participant twice")
    return index.sort(members)


type Scheduled = tuple[tuple[Intervention, tuple[ParticipantId, ...]], ...]


def interventions_by_round(
    index: ParticipantIndex, interventions: Iterable[Intervention]
) -> dict[int, Scheduled]:
    """Group changes by round with their targets, in declaration order."""
    rounds: dict[int, list[tuple[Intervention, tuple[ParticipantId, ...]]]] = {}
    for change in interventions:
        rounds.setdefault(change.at_round, []).append(
            (change, intervention_targets(index, change))
        )
    return {round_number: tuple(items) for round_number, items in rounds.items()}


SPEC_VERSION = 3


class ExecutionSpec(WireModel):
    """Declare one execution: its population, world, schedule, and limits."""

    schema_version: Annotated[Literal[3], BeforeValidator(integer_version)] = (
        SPEC_VERSION
    )
    execution_id: ExecutionId
    rounds: Annotated[int, Field(ge=1, le=MAX_ROUNDS)]
    seed: Annotated[int, Field(ge=0, le=MAX_SAFE_INTEGER)] | None = None
    commit_order: Literal["shuffled", "declared"] = "shuffled"
    # Earlier rounds whose model turns a request repeats. Zero repeats none;
    # None repeats all. The current update is always complete.
    memory_rounds: Annotated[int, Field(ge=0, le=MAX_ROUNDS)] | None = 5
    view: ViewSettings = Field(default_factory=ViewSettings)
    participants: Annotated[
        tuple[ParticipantSpec, ...],
        Field(min_length=1, max_length=MAX_PARTICIPANTS, strict=False),
    ]
    groups: dict[
        Annotated[str, AfterValidator(group_name)],
        Annotated[tuple[Ref, ...], Field(strict=False)],
    ] = Field(default_factory=dict)
    # Spec authors may write lists; tuples keep the stored spec immutable.
    records: Annotated[tuple[RecordSpec, ...], Field(strict=False)] = ()
    documents: Annotated[tuple[DocumentSpec, ...], Field(strict=False)] = ()
    channels: Annotated[tuple[ChannelSpec, ...], Field(strict=False)] = ()
    scopes: Annotated[tuple[ScopeSpec, ...], Field(strict=False)] = ()
    factories: Annotated[tuple[FactorySpec, ...], Field(strict=False)] = ()
    provider_payers: Annotated[tuple[ProviderPayerSpec, ...], Field(strict=False)] = ()
    interventions: Annotated[tuple[Intervention, ...], Field(strict=False)] = ()
    completion_policy_digest: ContentDigest | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    limits: Limits = Field(default_factory=Limits)

    @property
    def action_capacity(self) -> int:
        """Return the most actions that the declared schedule can admit."""
        return sum(self.action_limits().values()) * self.rounds

    def action_limits(self) -> dict[ParticipantId, int]:
        """Return how many actions each participant may take in one round.

        A participant's own allowance applies; otherwise the run's limit.
        """
        default = self.limits.max_actions_per_round
        return {
            item.participant_id: item.max_actions_per_round or default
            for item in self.participants
        }

    def action_limit(self, participant_id: ParticipantId) -> int:
        """Return how many actions one participant may take in one round."""
        allowance = self.participant(participant_id).max_actions_per_round
        return allowance or self.limits.max_actions_per_round

    @property
    def effective_seed(self) -> int:
        """Return the declared seed, or one derived from the execution ID."""
        if self.seed is not None:
            return self.seed
        digest = hashlib.sha256(str(self.execution_id).encode()).digest()
        return int.from_bytes(digest[:8], "big") & MAX_SAFE_INTEGER

    def active_rounds(self) -> dict[ParticipantId, int]:
        """Return the most rounds in which each participant can take a turn.

        The initial activity and the participation changes decide a declared
        participant's rounds exactly. A worker slot that a participant can
        start counts every round from round 1; a slot that no participant can
        start counts none.
        """
        index = self.participant_index()
        changes: dict[ParticipantId, list[tuple[int, bool]]] = {}
        granted: set[str] = set()
        for change in self.interventions:
            if isinstance(change, ParticipationChange):
                for target in intervention_targets(index, change):
                    changes.setdefault(target, []).append(
                        (change.at_round, change.active)
                    )
            elif isinstance(change, AccessChange) and change.active:
                if CREATE in change.rights:
                    granted.add(change.resource_id)
        reachable = {
            slot.participant_id
            for factory in self.factories
            if isinstance(factory, WorkerFactory)
            and (factory.access.get(CREATE) or factory.factory_id in granted)
            for slot in factory.slots
        }
        slots = self.worker_slots()
        rounds: dict[ParticipantId, int] = {}
        for participant in self.participants:
            identity = participant.participant_id
            if identity in slots:
                rounds[identity] = self.rounds - 1 if identity in reachable else 0
                continue
            turns = 0
            active, since = participant.active, 0
            for round_number, state in changes.get(identity, ()):
                if active:
                    turns += round_number - since
                active, since = state, round_number
            if active:
                turns += self.rounds - since
            rounds[identity] = turns
        return rounds

    @property
    def scheduled_model_turns(self) -> int:
        """Return the most model turns that the declaration can schedule."""
        rounds = self.active_rounds()
        return sum(
            rounds[item.participant_id]
            for item in self.participants
            if item.mode in {ParticipantMode.LIVE, ParticipantMode.CONTROLLED}
        )

    @property
    def failure_threshold(self) -> int:
        """Return the most failed or unknown decisions before the run stops."""
        if self.limits.max_failed_decisions is not None:
            return self.limits.max_failed_decisions
        return max(3, -(-self.scheduled_model_turns * 5 // 100))

    def participant_index(self) -> ParticipantIndex:
        return ParticipantIndex(
            ((item.participant_id, item.name) for item in self.participants),
            self.groups,
        )

    def resource_kinds(self) -> dict[str, ResourceKind]:
        """Return every declared resource ID with its kind."""
        kinds: dict[str, ResourceKind] = {}
        for identity, kind in (
            *((item.record_id, ResourceKind.RECORD) for item in self.records),
            *((item.document_id, ResourceKind.DOCUMENT) for item in self.documents),
            *((item.channel_id, ResourceKind.CHANNEL) for item in self.channels),
            *((item.factory_id, ResourceKind.FACTORY) for item in self.factories),
        ):
            if identity in kinds:
                raise ValueError(f"Resource IDs must be unique: {identity}")
            kinds[identity] = kind
        return kinds

    def participant(self, participant_id: ParticipantId) -> ParticipantSpec:
        for item in self.participants:
            if item.participant_id == participant_id:
                return item
        raise KeyError(participant_id)

    def payer_for(self, participant_id: ParticipantId) -> ProviderPayerSpec | None:
        return next(
            (
                payer
                for payer in self.provider_payers
                if participant_id in payer.members
            ),
            None,
        )

    def worker_slots(self) -> dict[ParticipantId, WorkerFactory]:
        return {
            slot.participant_id: factory
            for factory in self.factories
            if isinstance(factory, WorkerFactory)
            for slot in factory.slots
        }

    @model_validator(mode="after")
    def check_world(self) -> Self:
        index = self.participant_index()
        kinds = self.resource_kinds()
        scopes = {scope.scope_id for scope in self.scopes}
        if len(scopes) != len(self.scopes):
            raise ValueError("Scope IDs must be unique")
        if scopes & kinds.keys():
            raise ValueError("Scope IDs and resource IDs must differ")
        names: set[tuple[ResourceKind, str]] = set()
        for identity, name in (
            *((item.record_id, item.name) for item in self.records),
            *((item.document_id, item.name) for item in self.documents),
            *((item.channel_id, item.name) for item in self.channels),
            *((item.factory_id, item.name) for item in self.factories),
        ):
            key = (kinds[identity], name or identity)
            resource_name(key[1])
            if key in names:
                raise ValueError(f"Display names must be unique per kind: {key[1]}")
            names.add(key)
        for item in self.records:
            _check_access(
                index, ResourceKind.RECORD, item.record_id, item.access, item.ceiling
            )
        for item in self.documents:
            _check_access(
                index,
                ResourceKind.DOCUMENT,
                item.document_id,
                item.access,
                item.ceiling,
            )
        for item in self.channels:
            _check_access(
                index, ResourceKind.CHANNEL, item.channel_id, item.access, item.ceiling
            )
        documents = {item.document_id for item in self.documents}
        slots: set[ParticipantId] = set()
        for factory in self.factories:
            _check_access(
                index, ResourceKind.FACTORY, factory.factory_id, factory.access, None
            )
            if factory.scope_id is not None and factory.scope_id not in scopes:
                raise ValueError("Factory references an absent scope")
            if isinstance(factory, DocumentFactory):
                for right in factory.created_ceiling:
                    if right not in STANDARD_RIGHTS[ResourceKind.DOCUMENT]:
                        raise ValueError(f"Documents have no right {right}")
                expand(index, factory.created_ceiling)
            elif isinstance(factory, ChannelFactory):
                index.resolve(factory.allowed_members)
                lifetime = factory.max_lifetime_rounds
                if lifetime is not None and lifetime >= self.rounds:
                    raise ValueError("Channel lifetime exceeds the usable rounds")
            else:
                self._check_worker_factory(factory, documents, slots)
        for participant in self.participants:
            allowance = participant.max_actions_per_round
            if allowance is not None and allowance > self.limits.max_actions_per_round:
                raise ValueError(
                    f"The action allowance of {participant.name} exceeds "
                    "limits.max_actions_per_round"
                )
            if participant.shown is not None and not set(participant.shown) <= {
                *(item.record_id for item in self.records),
                *documents,
            }:
                raise ValueError(
                    "Shown resources must be declared records or documents"
                )
        self._check_payers(index)
        ceilings = self._ceilings(index)
        self._check_interventions(index, kinds, slots, ceilings)
        self._check_due(ceilings)
        if self.keep_rounds and self.memory_rounds is None:
            raise ValueError("keep_rounds needs a bounded memory_rounds")
        return self

    @property
    def keep_rounds(self) -> int:
        """Return the longest time that a channel keeps a delivered message."""
        return max(
            (
                item.keep_rounds
                for item in (*self.channels, *self.factories)
                if isinstance(item, ChannelSpec | ChannelFactory)
            ),
            default=0,
        )

    def _check_due(
        self, ceilings: dict[str, frozenset[tuple[ParticipantId, str]]]
    ) -> None:
        for record in self.records:
            if not record.due_rounds:
                continue
            if not self.view.check_calls:
                raise ValueError("due_rounds requires view.check_calls")
            if record.due_rounds[-1] >= self.rounds:
                raise ValueError("A due round is outside the execution rounds")
            writers = {
                holder for holder, right in ceilings[record.record_id] if right == WRITE
            }
            if len(writers) != 1:
                raise ValueError(
                    f"A due record must have one possible writer: {record.record_id}"
                )

    def due_writes(self) -> dict[ParticipantId, dict[int, frozenset[str]]]:
        """Return, for each writer, the records due in each round.

        Compute it once for a run: it expands every declared ceiling.
        """
        ceilings = self._ceilings(self.participant_index())
        due: dict[ParticipantId, dict[int, set[str]]] = {}
        for record in self.records:
            if not record.due_rounds:
                continue
            writer = next(
                holder for holder, right in ceilings[record.record_id] if right == WRITE
            )
            for round_number in record.due_rounds:
                due.setdefault(writer, {}).setdefault(round_number, set()).add(
                    record.record_id
                )
        return {
            writer: {key: frozenset(value) for key, value in rounds.items()}
            for writer, rounds in due.items()
        }

    def declared_ceilings(self) -> dict[str, frozenset[tuple[ParticipantId, str]]]:
        """Return the (holder, right) ceiling of each declared resource."""
        return self._ceilings(self.participant_index())

    def _ceilings(
        self, index: ParticipantIndex
    ) -> dict[str, frozenset[tuple[ParticipantId, str]]]:
        """Return the declared ceiling of each declared resource."""
        ceilings: dict[str, frozenset[tuple[ParticipantId, str]]] = {}
        for identity, access, ceiling in (
            *((item.record_id, item.access, item.ceiling) for item in self.records),
            *((item.document_id, item.access, item.ceiling) for item in self.documents),
            *((item.factory_id, item.access, None) for item in self.factories),
        ):
            ceilings[identity] = expand(
                index, ceiling if ceiling is not None else access
            )
        for channel in self.channels:
            pairs = expand(
                index,
                channel.ceiling if channel.ceiling is not None else channel.access,
            )
            if channel.public:
                pairs |= {
                    (participant, right)
                    for participant in index.order
                    for right in ("read", "write")
                }
            ceilings[channel.channel_id] = pairs
        return ceilings

    def _check_worker_factory(
        self,
        factory: WorkerFactory,
        documents: set[str],
        slots: set[ParticipantId],
    ) -> None:
        if factory.max_lifetime_rounds >= self.rounds:
            raise ValueError("Worker lifetime exceeds the usable rounds")
        if not set(factory.allowed_documents) <= documents:
            raise ValueError("Inheritable documents must be declared documents")
        for slot in factory.slots:
            if slot.participant_id in slots:
                raise ValueError("Each worker slot belongs to one factory")
            slots.add(slot.participant_id)
            try:
                actor = self.participant(slot.participant_id)
            except KeyError:
                raise ValueError("Worker slot names an absent participant") from None
            if actor.active:
                raise ValueError("Worker slots must be declared inactive")
            if (actor.policy_id, actor.policy_version, actor.policy_digest) != (
                slot.policy_id,
                slot.policy_version,
                slot.policy_digest,
            ):
                raise ValueError("Worker slot differs from its declared policy")
            if actor.mode == ParticipantMode.LIVE and not self.provider_payers:
                raise AuthoringError(AuthoringReason.WORKER_PAYER, actor.name)

    def _check_payers(self, index: ParticipantIndex) -> None:
        assigned: set[ParticipantId] = set()
        payer_ids: set[str] = set()
        for payer in self.provider_payers:
            if payer.payer_id in payer_ids:
                raise ValueError("Payer IDs must be unique")
            payer_ids.add(payer.payer_id)
            for member in payer.members:
                if member not in index:
                    raise ValueError("Payer references an absent participant")
                if member in assigned:
                    raise ValueError("Each participant has at most one payer")
                assigned.add(member)
            if (
                payer.max_calls > self.action_capacity * 4
                or payer.max_preflights > self.action_capacity * 4
            ):
                raise ValueError("Payer attempts exceed the execution limit")
        for actor in self.participants:
            if (
                actor.mode in {ParticipantMode.LIVE, ParticipantMode.CONTROLLED}
                and self.provider_payers
                and actor.participant_id not in assigned
            ):
                raise AuthoringError(AuthoringReason.MISSING_PAYER, actor.name)
        for factory in self.factories:
            if not isinstance(factory, WorkerFactory) or not self.provider_payers:
                continue
            parents = expand(index, factory.access)
            members = {holder for holder, _ in parents} | {
                slot.participant_id for slot in factory.slots
            }
            payers = {
                None if (payer := self.payer_for(member)) is None else payer.payer_id
                for member in members
            }
            if len(payers) != 1 or None in payers:
                raise ValueError("Worker parents and workers must share one payer")

    def _check_interventions(
        self,
        index: ParticipantIndex,
        kinds: dict[str, ResourceKind],
        slots: set[ParticipantId],
        ceilings: dict[str, frozenset[tuple[ParticipantId, str]]],
    ) -> None:
        previous = 0
        seen: set[tuple[str, str, int]] = set()
        for change in self.interventions:
            if change.at_round >= self.rounds:
                raise ValueError("Intervention round exceeds the execution schedule")
            if change.at_round < previous:
                raise ValueError("Interventions must follow nondecreasing round order")
            previous = change.at_round
            targets = intervention_targets(index, change)
            if any(target in slots for target in targets) and not isinstance(
                change, AccessChange
            ):
                raise ValueError("Scheduled controls cannot target worker slots")
            resource = ""
            if isinstance(change, AccessChange):
                kind = kinds.get(change.resource_id)
                if kind is None:
                    raise ValueError("Access change references an absent resource")
                if (
                    kind is not ResourceKind.RECORD
                    and not set(change.rights) <= (STANDARD_RIGHTS[kind])
                ):
                    raise ValueError("Access change names a right the kind lacks")
                if change.active:
                    for target in targets:
                        if (
                            not {(target, right) for right in change.rights}
                            <= ceilings[change.resource_id]
                        ):
                            name = self.participant(target).name
                            raise ValueError(
                                f"Access change at round {change.at_round} gives "
                                f"{name} a right outside the ceiling of "
                                f"{change.resource_id}"
                            )
                resource = f":{change.resource_id}"
            elif isinstance(change, ContextReset) and change.shown is not None:
                shown = set(change.shown)
                if len(shown) != len(change.shown) or not shown <= {
                    key
                    for key, kind in kinds.items()
                    if kind in {ResourceKind.RECORD, ResourceKind.DOCUMENT}
                }:
                    raise ValueError("Context reset shows an absent resource")
            # Uniqueness holds per participant, so a group change cannot
            # overlap an individual change of the same kind and round.
            for target in targets:
                key = (change.kind, f"{target}{resource}", change.at_round)
                if key in seen:
                    name = self.participant(target).name
                    raise ValueError(
                        f"Two {change.kind} changes at round {change.at_round} "
                        f"name {name}{resource}"
                    )
                seen.add(key)


def _check_access(
    index: ParticipantIndex,
    kind: ResourceKind,
    identity: str,
    access: AccessMap,
    ceiling: AccessMap | None,
) -> None:
    for rights in (access, ceiling or {}):
        for right in rights:
            if kind is not ResourceKind.RECORD and right not in STANDARD_RIGHTS[kind]:
                raise ValueError(f"{identity}: a {kind.value} has no right {right}")
    granted = expand(index, access)
    if ceiling is not None and not granted <= expand(index, ceiling):
        raise ValueError(
            f"{identity}: initial access gives rights outside the ceiling. "
            "Add them to the ceiling."
        )


class Action(WireModel):
    """Propose one change to the world on behalf of one participant."""

    schema_version: Annotated[Literal[1], BeforeValidator(integer_version)] = 1
    execution_id: ExecutionId
    participant_id: ParticipantId
    action_id: ActionId
    name: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
    target: ResourceId
    arguments: Payload = Field(default_factory=dict)
    expected_version: Counter | None = None


class Result(WireModel):
    """Retain the authoritative outcome of one action."""

    schema_version: Annotated[Literal[1], BeforeValidator(integer_version)] = 1
    execution_id: ExecutionId
    participant_id: ParticipantId
    action_id: ActionId
    sequence: PositiveCounter
    name: str
    target: ResourceId
    request_digest: ContentDigest
    outcome: Outcome
    reason: str | None = None
    # Created resource or activation IDs. The actor always receives them.
    created: tuple[str, ...] = ()
    # World content (versions, values). Delivered only with read on the target.
    details: Payload = Field(default_factory=dict)
    round: Counter
    caused_by: tuple[PositiveCounter, ...] = ()
    access_version: Counter = 0


class DeliveredView(WireModel):
    """Hold one participant's view content for one round.

    `content` is a pure function of the world log at `cut_sequence`.
    """

    schema_version: Annotated[Literal[1], BeforeValidator(integer_version)] = 1
    execution_id: ExecutionId
    participant_id: ParticipantId
    view_id: ViewId
    round: Counter
    cut_sequence: Counter
    access_version: Counter
    content: Payload


class ViewRecord(WireModel):
    """Retain a delivered view as references to logged facts.

    `delivered` and `dropped` list inbox entries as (event sequence, slot,
    kind, reference). The reference is a notice's effect index or the message
    sequence of a history entry, and 0 otherwise.
    """

    schema_version: Annotated[Literal[1], BeforeValidator(integer_version)] = 1
    execution_id: ExecutionId
    participant_id: ParticipantId
    view_id: ViewId
    round: Counter
    cut_sequence: Counter
    access_version: Counter
    content_digest: ContentDigest
    records: tuple[tuple[ResourceId, Counter], ...]
    documents: tuple[tuple[ResourceId, Counter], ...]
    delivered: tuple[tuple[PositiveCounter, Counter, str, Counter], ...]
    dropped: tuple[tuple[PositiveCounter, Counter, str, Counter], ...]
    # Messages delivered in earlier rounds that the view shows again; see
    # `ChannelSpec.keep_rounds`.
    kept: tuple[tuple[PositiveCounter, Counter, str, Counter], ...] = Field(
        default=(), exclude_if=lambda value: not value
    )


def spec_warnings(spec: ExecutionSpec) -> tuple[str, ...]:
    """Return non-fatal design warnings. `mase validate` prints them.

    A warning names a declaration that is legal but often unintended.
    """
    index = spec.participant_index()
    names = {item.participant_id: item.name for item in spec.participants}
    warnings: list[str] = []
    declared: list[tuple[str, dict[str, tuple[str, ...]], bool]] = [
        *((item.record_id, item.access, False) for item in spec.records),
        *((item.document_id, item.access, False) for item in spec.documents),
        *((item.channel_id, item.access, item.public) for item in spec.channels),
    ]
    for resource_id, access, public in declared:
        if public:
            continue
        readers = set(index.resolve(access.get("read", ())))
        for right, refs in access.items():
            if right == "read":
                continue
            for holder in index.resolve(refs):
                if holder not in readers:
                    warnings.append(
                        f"{names[holder]} holds {right} on {resource_id} without "
                        "read: a blind writer receives the status of its actions "
                        "but no versions or content. Intended?"
                    )
    for channel in spec.channels:
        if channel.public:
            continue
        if channel.access.get("read") and not channel.access.get("write"):
            warnings.append(
                f"Channel {channel.channel_id} has readers but nobody can send."
            )
    for item in spec.documents:
        ceiling = item.ceiling or item.access
        if not ceiling.get("share") and ceiling != item.access:
            warnings.append(
                f"Document {item.document_id} has a wider ceiling but nobody can "
                "share it, so the ceiling is unused."
            )
    return tuple(warnings)
