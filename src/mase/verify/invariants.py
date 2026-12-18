"""Check world invariants from the log alone, independently of the world rules.

This module must not import `mase.world.rules` or the modules that use it. It
keeps its own small model of access rows, versions, deliveries, and counters,
so a defect in the shared rules cannot hide from these checks. Each check
names the invariant (I-2 to I-12, I-16 to I-19) that it enforces. I-1, the
hash chain, is checked by the log reader.
"""

import hashlib
from collections import defaultdict
from dataclasses import dataclass, field
from typing import cast
from uuid import UUID

from mase.declaration import DeclarationReader
from mase.encoding import JsonValue, canonical_bytes, digest
from mase.evidence_types import (
    WORLD_EVENT_KINDS,
    InvalidEvidence,
    evidence_integer,
    evidence_model,
    evidence_object,
    evidence_text,
)
from mase.schemas import (
    Action,
    ExecutionSpec,
    Outcome,
    ParticipantId,
    Result,
    ViewRecord,
)
from mase.world.access import ParticipantIndex
from mase.world.effects import (
    AccessChanged,
    DocumentChanged,
    Effect,
    EffectList,
    MessageSent,
    NoticeIssued,
    ParticipantActive,
    RecordChanged,
    ResourceClosed,
    ResourceCreated,
    UsageCharged,
    WorkerRequested,
)


class InvariantViolation(InvalidEvidence):
    """Report the first invariant that a world log breaks."""

    def __init__(self, invariant: str, message: str) -> None:
        self.invariant = invariant
        super().__init__(f"{invariant}: {message}")


def _fail(invariant: str, message: str) -> InvariantViolation:
    return InvariantViolation(invariant, message)


@dataclass(slots=True)
class _Row:
    holder: str
    resource: str
    right: str
    status: str
    grantor: str | None
    parent: int | None
    cause: str


@dataclass(slots=True)
class _Resource:
    kind: str
    write_check: str
    owner: str | None
    factory: str | None
    version: int = -1
    closed: bool = False
    budget: int | None = None
    scope: str | None = None
    allow_leave: bool = True
    message_form: str = "text"
    body_schema: JsonValue = None


def _conforms(value: JsonValue, schema: JsonValue) -> bool:
    """I-19 apart from the world rules: whether a value fits a content schema."""
    if not isinstance(schema, dict):
        return False
    encoded = canonical_bytes(value)
    if "const" in schema and encoded != canonical_bytes(schema["const"]):
        return False
    if "enum" in schema and all(
        encoded != canonical_bytes(item)
        for item in cast(list[JsonValue], schema["enum"])
    ):
        return False
    options = schema.get("anyOf")
    if isinstance(options, list) and not any(
        _conforms(value, item) for item in options
    ):
        return False
    declared = schema.get("type")
    kinds = [declared] if isinstance(declared, str) else declared or []
    if kinds and not any(_is_kind(value, str(kind)) for kind in cast(list[str], kinds)):
        return False
    if isinstance(value, dict):
        properties = schema.get("properties")
        if isinstance(properties, dict):
            if any(
                name not in value
                for name in cast(list[str], schema.get("required", []))
            ):
                return False
            if any(
                name not in properties or not _conforms(item, properties[name])
                for name, item in value.items()
            ):
                return False
    if isinstance(value, list) and "items" in schema:
        if not all(_conforms(item, schema["items"]) for item in value):
            return False
    size = (
        len(value)
        if isinstance(value, str | list)
        else value
        if isinstance(value, int | float) and not isinstance(value, bool)
        else None
    )
    if size is not None:
        for key, below in (
            ("minLength", True),
            ("maxLength", False),
            ("minItems", True),
            ("maxItems", False),
            ("minimum", True),
            ("maximum", False),
        ):
            bound = schema.get(key)
            if isinstance(bound, int | float) and (
                size < bound if below else size > bound
            ):
                return False
    return True


def _is_kind(value: JsonValue, kind: str) -> bool:
    return {
        "null": value is None,
        "boolean": isinstance(value, bool),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "number": isinstance(value, int | float) and not isinstance(value, bool),
        "string": isinstance(value, str),
        "array": isinstance(value, list),
        "object": isinstance(value, dict),
    }[kind]


def _message_form(action: Action) -> str:
    """Return "text" or "body": the form of a send's content."""
    arguments = action.arguments
    return (
        "text"
        if isinstance(arguments, dict) and isinstance(arguments.get("text"), str)
        else "body"
    )


# Rights that a committed action needs on its target. Channel membership
# actions and access changes have their own checks below.
_WRITE_ACTIONS = {
    "set_record",
    "write_document",
    "append_document",
    "edit_document",
    "send_message",
}
_CREATE_ACTIONS = {"create_document", "create_channel", "activate_worker"}
_VERSIONED = {"set_record", "write_document", "append_document", "edit_document"}


class _Bits:
    """Hold a set of event sequences in one bit each."""

    def __init__(self) -> None:
        self._bytes = bytearray()

    def add(self, sequence: int) -> None:
        index, bit = divmod(sequence, 8)
        if index >= len(self._bytes):
            self._bytes.extend(bytes(index + 1 - len(self._bytes)))
        self._bytes[index] |= 1 << bit

    def __contains__(self, sequence: int) -> bool:
        index, bit = divmod(sequence, 8)
        return index < len(self._bytes) and bool(self._bytes[index] >> bit & 1)


@dataclass(slots=True)
class InvariantChecker:
    """Consume world events in order and raise on the first broken invariant."""

    spec: ExecutionSpec | None = None
    declaration: DeclarationReader = field(default_factory=DeclarationReader)
    customs: set[str] = field(default_factory=set[str])
    rows: dict[int, _Row] = field(default_factory=dict[int, _Row])
    open: dict[tuple[str, str, str], int] = field(
        default_factory=dict[tuple[str, str, str], int]
    )
    # Resource -> right -> the stored references of its ceiling.
    ceilings: dict[str, dict[str, tuple[str, ...]]] = field(
        default_factory=dict[str, dict[str, tuple[str, ...]]]
    )
    index: ParticipantIndex | None = None
    resources: dict[str, _Resource] = field(default_factory=dict[str, _Resource])
    names: set[tuple[str, str, str]] = field(default_factory=set[tuple[str, str, str]])
    # Row -> rows derived from it, and the rows that the current batch changed.
    children: dict[int, list[int]] = field(default_factory=dict[int, list[int]])
    touched: set[int] = field(default_factory=set[int])
    # Channel -> holders of an active read row, kept apart from the rules.
    readers: dict[str, set[str]] = field(default_factory=dict[str, set[str]])
    # Participant positions; a message audience is a bit mask over them.
    positions: dict[str, int] = field(default_factory=dict[str, int])
    # Actions per round that each participant may take.
    limits: dict[str, int] = field(default_factory=dict[str, int])
    # Message sequence -> channel, sender, audience mask, and the mask of
    # recipients that have not received it. A message leaves when all have,
    # unless its channel shows history to newcomers.
    messages: dict[int, tuple[str, str, int, int]] = field(
        default_factory=dict[int, tuple[str, str, int, int]]
    )
    history_channels: set[str] = field(default_factory=set[str])
    # Participant -> (sequence, slot) -> round and channel of each delivered
    # message, kept while a channel can still show it again.
    recent: dict[str, dict[tuple[int, int], tuple[int, str]]] = field(
        default_factory=dict[str, dict[tuple[int, int], tuple[int, str]]]
    )
    # The longest keep window of any channel; see `ChannelSpec.keep_rounds`.
    keep_rounds: int = 0
    history_delivered: set[tuple[str, int, int]] = field(
        default_factory=set[tuple[str, int, int]]
    )
    # Notices and results wait here until their one delivery.
    notices: dict[tuple[int, int], str] = field(
        default_factory=dict[tuple[int, int], str]
    )
    actors: dict[int, str] = field(default_factory=dict[int, str])
    # Event sequences that issued a message or a result, so a repeated
    # delivery is told apart from the delivery of an entry that never existed.
    sent: "_Bits" = field(default_factory=lambda: _Bits())
    answered: "_Bits" = field(default_factory=lambda: _Bits())
    notices_delivered: set[tuple[int, int]] = field(
        default_factory=set[tuple[int, int]]
    )
    round: int = 0
    order: list[str] = field(default_factory=list[str])
    ordered: set[str] = field(default_factory=set[str])
    proposals: dict[str, list[Action]] = field(default_factory=dict[str, list[Action]])
    decisions: dict[str, int] = field(default_factory=dict[str, int])
    pending: dict[str, str] = field(default_factory=dict[str, str])
    views: dict[str, str] = field(default_factory=dict[str, str])
    completed: dict[tuple[str, str], str] = field(
        default_factory=dict[tuple[str, str], str]
    )
    status: str = ""
    round_started: bool = False
    position: int = 0
    applied: dict[str, int] = field(default_factory=dict[str, int])
    sends: dict[str, int] = field(default_factory=dict[str, int])
    usage: dict[str, dict[str, int]] = field(
        default_factory=lambda: defaultdict(lambda: defaultdict(int))
    )
    created: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    live_channels: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    active: dict[str, bool] = field(default_factory=dict[str, bool])

    def _require(self) -> ExecutionSpec:
        if self.spec is None:
            raise InvalidEvidence("World log must start with its execution.")
        return self.spec

    def event(self, event: dict[str, JsonValue]) -> None:
        kind = evidence_text(event["kind"])
        if kind not in WORLD_EVENT_KINDS:
            raise InvalidEvidence(f"Unknown world event: {kind}")
        sequence = evidence_integer(event["sequence"])
        payload = evidence_object(event["payload"])
        if kind in {"execution.created", "execution.schedule"}:
            if kind == "execution.created":
                self.customs = set(evidence_object(payload["actions"]))
                self.declaration.created(payload)
            else:
                self.declaration.part(payload)
            spec = self.declaration.spec
            if spec is not None:
                self.spec = spec
                self.index = spec.participant_index()
                self.positions = {
                    str(item.participant_id): index
                    for index, item in enumerate(spec.participants)
                }
                self.keep_rounds = spec.keep_rounds
                self.limits = {
                    str(identity): limit
                    for identity, limit in spec.action_limits().items()
                }
                self.active = {
                    str(item.participant_id): item.active for item in spec.participants
                }
            return
        if self.declaration.pending:
            raise InvalidEvidence("Schedule parts must follow the creation event.")
        spec = self._require()
        if kind == "world.initialized":
            self._effects(self._list(payload["effects"]), sequence, None, None)
        elif kind == "round.started":
            self._round(payload, sequence)
        elif kind == "execution.status":
            target = evidence_text(payload["status"])
            transitions: dict[str, set[str]] = {
                "": {"ready"},
                "ready": {"running", "draining"},
                "running": {"draining"},
                "draining": {"frozen"},
                "frozen": set(),
            }
            if target not in transitions[self.status]:
                raise _fail("I-9", "Execution status transition is invalid")
            if target == "frozen" and self.pending:
                raise _fail("I-9", "A frozen execution has an open decision")
            self.status = target
        elif kind == "execution.stopped":
            if self.status != "draining":
                raise _fail("I-9", "Stop evidence requires closed admission")
            if payload.get("reason") in {"completed", "horizon_exhausted"}:
                self._settled()
        elif kind == "decision.started":
            participant = evidence_text(payload["participant_id"])
            view = evidence_text(payload["view_id"])
            if (
                self.status != "running"
                or payload["round"] != self.round
                or participant not in self.ordered
                or participant in self.pending
                or participant in self.decisions
                or self.views.get(view) != participant
                or self.applied
            ):
                raise _fail("I-9", "Decision start has no current delivered view")
            self.pending[participant] = view
        elif kind in {
            "decision.completed",
            "decision.failed",
            "decision.unknown",
            "decision.interrupted",
        }:
            participant = evidence_text(payload["participant_id"])
            if (
                self.pending.get(participant) != payload["view_id"]
                or payload["round"] != self.round
                or self.status
                not in ({"draining"} if kind == "decision.interrupted" else {"running"})
            ):
                raise _fail("I-9", "Decision end has no matching pending start")
            del self.pending[participant]
            self.decisions[participant] = sequence
            if kind == "decision.interrupted":
                return
            actions = payload["actions"]
            if not isinstance(actions, list):
                raise InvalidEvidence("Decision actions must be an array.")
            proposals = [evidence_model(Action, item) for item in actions]
            identities: dict[str, str] = {}
            for action in proposals:
                if (
                    str(action.participant_id) != participant
                    or action.execution_id != spec.execution_id
                ):
                    raise _fail(
                        "I-9", "Decision action identity differs from its participant"
                    )
                key = str(action.action_id)
                encoded = digest(action.model_dump(mode="json"))
                saved = self.completed.get((participant, key), identities.get(key))
                if saved is not None and saved != encoded:
                    raise _fail(
                        "I-9", "Action identity has conflicting proposal content"
                    )
                identities[key] = encoded
            self.proposals[participant] = proposals
            if "effects" in payload:
                effects = self._list(payload["effects"])
                if kind == "decision.completed" or any(
                    not isinstance(effect, NoticeIssued)
                    or str(effect.recipient) != participant
                    for effect in effects
                ):
                    raise InvalidEvidence("A decision issued an unexpected effect.")
                self._effects(effects, sequence, None, None)
        elif kind == "action":
            self._action(spec, payload, sequence)
        elif kind == "observation.delivered":
            record = evidence_model(ViewRecord, payload)
            participant = str(record.participant_id)
            self._delivery(record)
            if (
                self.status != "running"
                or record.round != self.round
                or participant not in self.ordered
            ):
                raise _fail("I-9", "A view belongs to no active round participant")
            self.views[str(record.view_id)] = participant

    @property
    def rounds_completed(self) -> int:
        """Return the number of rounds whose decisions and proposals settled."""
        if not self.round_started:
            return 0
        settled = not self.pending and all(
            item in self.proposals for item in self.order
        )
        settled = settled and all(
            (participant, str(action.action_id)) in self.completed
            for participant, proposals in self.proposals.items()
            for action in proposals
        )
        return self.round + int(settled)

    def finish(self) -> None:
        self._check_usage()

    # Rounds and order

    def _round(self, payload: dict[str, JsonValue], sequence: int) -> None:
        if self.status != "running":
            raise _fail("I-9", "A round started after admission closed")
        if self.round_started:
            self._settled()
        number = evidence_integer(payload["round"])
        if number != (self.round + 1 if self.round_started else 0):
            raise _fail("I-9", "Rounds must start in order")
        self.round_started = True
        self.round = number
        order = payload["order"]
        if not isinstance(order, list):
            raise InvalidEvidence("Round order must be an array.")
        self.order = [str(item) for item in order]
        self.ordered = set(self.order)
        self.proposals = {}
        self.decisions = {}
        self.pending = {}
        self.views = {}
        self.position = 0
        self.applied = {}
        self.sends = {}
        self._effects(self._list(payload["effects"]), sequence, None, None)
        self._check_order()

    def _check_order(self) -> None:
        """I-9: the round order is the seeded order of active participants."""
        spec = self._require()
        listed = [
            str(item.participant_id)
            for item in spec.participants
            if self.active[str(item.participant_id)]
        ]
        if spec.commit_order == "shuffled":
            seed = spec.seed
            if seed is None:
                raw = hashlib.sha256(str(spec.execution_id).encode()).digest()
                seed = int.from_bytes(raw[:8], "big") & (2**53 - 1)
            listed.sort(
                key=lambda item: hashlib.sha256(
                    f"{seed}:{self.round}:{item}".encode()
                ).digest()
            )
        if listed != self.order:
            raise _fail("I-9", "The round order differs from the declared order")

    def _settled(self) -> None:
        """Require a receipt for every proposal at a completed round boundary."""
        if not self.round_started:
            return
        if self.pending or any(
            participant not in self.proposals for participant in self.order
        ):
            raise _fail("I-9", "A round ended before its decisions settled")
        for participant, proposals in self.proposals.items():
            if any(
                (participant, str(action.action_id)) not in self.completed
                for action in proposals
            ):
                raise _fail(
                    "I-9", "A round ended before its proposals received results"
                )

    def _next_in_order(self, action: Action) -> None:
        """I-9: actions apply in the round order, each batch in proposal order."""
        participant = str(action.participant_id)
        if len(self.proposals) != len(self.order):
            raise _fail("I-9", "An action applied before all decisions ended")
        while self.position < len(self.order):
            current = self.order[self.position]
            queue = self.proposals.get(current)
            if queue is None:
                raise _fail("I-9", "An action applied before all decisions ended")
            while queue and (current, str(queue[0].action_id)) in self.completed:
                queue.pop(0)
            if queue:
                break
            self.position += 1
        if self.position >= len(self.order) or self.order[self.position] != participant:
            raise _fail("I-9", "An action applied outside the recorded order")
        queue = self.proposals[participant]
        if canonical_bytes(queue[0].model_dump(mode="json")) != canonical_bytes(
            action.model_dump(mode="json")
        ):
            raise _fail("I-9", "An action differs from its ordered proposal")
        queue.pop(0)

    # Actions

    def _active(self, holder: str, resource: str, right: str) -> bool:
        row_id = self.open.get((holder, resource, right))
        return row_id is not None and self.rows[row_id].status == "active"

    def _action(
        self, spec: ExecutionSpec, payload: dict[str, JsonValue], sequence: int
    ) -> None:
        action = evidence_model(Action, payload["action"])
        result = evidence_model(Result, payload["result"])
        actor = str(action.participant_id)
        key = (actor, str(action.action_id))
        if (
            self.status != "running"
            or action.execution_id != spec.execution_id
            or key in self.completed
        ):
            raise _fail("I-9", "Action admission or execution identity is invalid")
        self._next_in_order(action)
        if (
            (
                result.execution_id,
                result.participant_id,
                result.action_id,
                result.name,
                result.target,
            )
            != (
                action.execution_id,
                action.participant_id,
                action.action_id,
                action.name,
                action.target,
            )
            or result.sequence != sequence
            or result.round != self.round
            or result.request_digest != digest(action.model_dump(mode="json"))
            or result.caused_by != (self.decisions[actor],)
        ):
            raise _fail("I-9", "Receipt identity differs from its action or decision")
        self.completed[key] = result.request_digest
        count = self.applied.get(actor, 0) + 1
        self.applied[actor] = count
        if count > self.limits[actor]:
            raise _fail("I-10", "A participant exceeded its actions per round")
        self.actors[sequence] = actor
        self.answered.add(sequence)
        effects = self._list(payload["effects"])
        target = self.resources.get(action.target)
        if result.outcome is Outcome.COMMITTED:
            if target is None or target.closed:
                raise _fail("I-6", "A committed action names an unavailable target")
            self._authorized(action, target)
            if action.name in _VERSIONED or action.name in self.customs:
                self._versioned(action, target, effects)
            if action.name == "send_message":
                if target.message_form not in {_message_form(action), "any"}:
                    raise _fail("I-12", "A message has a form its channel refuses")
                body = (
                    action.arguments.get("body")
                    if isinstance(action.arguments, dict)
                    else None
                )
                if (
                    _message_form(action) == "body"
                    and target.body_schema is not None
                    and not _conforms(body, target.body_schema)
                ):
                    raise _fail("I-19", "A message body breaks its channel's shape")
                budget = target.budget
                sent = self.sends.get(action.target, 0) + 1
                self.sends[action.target] = sent
                if budget is not None and sent > budget:
                    raise _fail("I-12", "A channel exceeded its message budget")
        elif result.reason in {"invalid_value", "invalid_body"} and (
            action.name in {"set_record", "send_message"}
        ):
            self._refused_shape(action, target)
        elif result.reason == "message_form":
            if target is None or target.message_form in {_message_form(action), "any"}:
                raise _fail("I-12", "A message was refused in a form its channel takes")
        elif result.reason == "channel_budget":
            budget = None if target is None else target.budget
            if budget is None or self.sends.get(action.target, 0) < budget:
                raise _fail("I-12", "A send was refused below the channel budget")
        elif effects:
            raise _fail("I-6", "A refused action changed the world")
        self._effects(effects, sequence, actor, action)

    def _authorized(self, action: Action, target: _Resource) -> None:
        """I-6: the actor held the needed right when the action applied."""
        actor = str(action.participant_id)
        name = action.name
        if name in _WRITE_ACTIONS:
            needed = self._active(actor, action.target, "write")
        elif name in _CREATE_ACTIONS:
            needed = self._active(actor, action.target, "create")
        elif name in self.customs:
            needed = self._active(actor, action.target, name)
        elif name in {"share"}:
            needed = self._active(actor, action.target, "share")
        elif name in {"remove_member", "invite"}:
            needed = (
                self._active(actor, action.target, "share")
                or target.owner == actor
                or (name == "invite" and self._active(actor, action.target, "read"))
            )
        elif name == "close_channel":
            needed = target.owner == actor
        elif name == "leave_channel":
            needed = target.allow_leave and self._active(actor, action.target, "read")
        elif name == "revoke":
            needed = True  # Checked per row in _access (owner or grant chain).
        elif name == "respond_invitation":
            needed = True  # Checked per row in _access (pending rows only).
        elif name == "join_channel":
            needed = self._in_ceiling(actor, action.target, "read")
        else:
            raise _fail("I-6", f"Unknown committed action {name}")
        if not needed:
            raise _fail("I-6", f"{name} committed without the needed right")

    def _versioned(
        self, action: Action, target: _Resource, effects: list[Effect]
    ) -> None:
        """I-2: a version-checked write by a reader names the replaced version.

        A writer without read cannot see the version, so its writes are not
        checked.
        """
        if (
            target.write_check == "version"
            and self._active(str(action.participant_id), action.target, "read")
            and action.expected_version != target.version
        ):
            raise _fail("I-2", "A write committed with a stale expected version")
        if not any(
            isinstance(effect, RecordChanged | DocumentChanged)
            and effect.resource_id == action.target
            for effect in effects
        ):
            raise _fail("I-2", "A committed write did not change its target")

    # Effects

    def _list(self, value: JsonValue) -> list[Effect]:
        return list(evidence_model(EffectList, {"effects": value}).effects)

    def _effects(
        self,
        effects: list[Effect],
        sequence: int,
        actor: str | None,
        action: Action | None,
    ) -> None:
        for index, effect in enumerate(effects):
            if isinstance(effect, ResourceCreated):
                self._created(effect)
            elif isinstance(effect, RecordChanged | DocumentChanged):
                self._changed(effect)
            elif isinstance(effect, MessageSent):
                self._message(effect, sequence)
            elif isinstance(effect, AccessChanged):
                self._access(effect, actor, action)
            elif isinstance(effect, ResourceClosed):
                resource = self.resources[effect.resource_id]
                resource.closed = True
                if resource.scope is not None:
                    self.live_channels[resource.scope] -= 1
            elif isinstance(effect, NoticeIssued):
                self.notices[(sequence, index)] = str(effect.recipient)
            elif isinstance(effect, UsageCharged):
                self._charge(effect)
            elif isinstance(effect, WorkerRequested):
                self._worker(effect)
            elif isinstance(effect, ParticipantActive):
                self.active[str(effect.participant)] = effect.active
        self._cascade_complete()

    def _created(self, effect: ResourceCreated) -> None:
        """I-18: created names are unique for each kind in their namespace."""
        namespace = "" if effect.namespace is None else str(effect.namespace)
        key = (effect.resource_kind.value, namespace, effect.name)
        if key in self.names or effect.resource_id in self.resources:
            raise _fail("I-18", "A resource name or ID was created twice")
        self.names.add(key)
        channel = effect.channel
        if channel is not None and channel.history_for_newcomers:
            self.history_channels.add(effect.resource_id)
        scope = None if channel is None else channel.scope_id
        if channel is not None:
            assert self.spec is not None
            expected_leave: bool | None = None
            expected_form: str | None = None
            if effect.factory_id is None:
                declaration = next(
                    (
                        item
                        for item in self.spec.channels
                        if item.channel_id == effect.resource_id
                    ),
                    None,
                )
                if declaration is not None:
                    expected_leave = declaration.allow_leave
                    expected_form = declaration.message_form
            else:
                factory = next(
                    (
                        item
                        for item in self.spec.factories
                        if item.factory_id == effect.factory_id
                    ),
                    None,
                )
                if factory is not None and factory.kind == "channel":
                    expected_leave = factory.allow_leave
                    expected_form = factory.message_form
            if expected_leave is None or channel.allow_leave != expected_leave:
                raise _fail(
                    "I-6", "Channel departure policy differs from its declaration"
                )
            if channel.message_form != expected_form:
                raise _fail("I-12", "Channel message form differs from its declaration")
        self.resources[effect.resource_id] = _Resource(
            kind=effect.resource_kind.value,
            write_check=effect.write_check.value,
            owner=None if effect.owner is None else str(effect.owner),
            factory=effect.factory_id,
            budget=None if channel is None else channel.max_messages_per_round,
            scope=scope,
            allow_leave=channel.allow_leave if channel else True,
            message_form=channel.message_form if channel else "text",
            body_schema=channel.body_schema if channel else None,
        )
        if effect.resource_kind.value in {"record", "document"}:
            self.resources[effect.resource_id].version = -1
        self.ceilings[effect.resource_id] = effect.ceiling
        if effect.factory_id is not None:
            creator = "" if effect.namespace is None else str(effect.namespace)
            if effect.resource_kind.value in {"document", "channel"}:
                self.created[f"factory:{effect.factory_id}:{creator}"] += 1
            if scope is not None:
                self.live_channels[scope] += 1

    def _record_schema(self, record_id: str) -> JsonValue:
        spec = self._require()
        return next(
            (item.value_schema for item in spec.records if item.record_id == record_id),
            None,
        )

    def _refused_shape(self, action: Action, target: "_Resource | None") -> None:
        """I-19: check that a refused write violates the declared schema."""
        arguments = action.arguments if isinstance(action.arguments, dict) else {}
        if action.name == "set_record":
            schema = self._record_schema(action.target)
            content = arguments.get("value")
        else:
            schema = None if target is None else target.body_schema
            content = arguments.get("body")
        if schema is None or _conforms(content, schema):
            raise _fail("I-19", "A write that fits its shape was refused")

    def _changed(self, effect: RecordChanged | DocumentChanged) -> None:
        """I-2: each committed change raises the version by exactly one.

        I-17: a custom action's declared reads name the current versions.
        """
        resource = self.resources.get(effect.resource_id)
        if resource is None:
            raise _fail("I-2", "A change names an absent resource")
        if effect.version != resource.version + 1:
            raise _fail("I-2", "A version did not rise by exactly one")
        resource.version = effect.version
        if isinstance(effect, RecordChanged):
            schema = self._record_schema(effect.resource_id)
            empty = (
                effect.version == 0
                and effect.value is None
                and any(
                    r.record_id == effect.resource_id and r.empty_initial
                    for r in self._require().records
                )
            )
            if schema is not None and not empty and not _conforms(effect.value, schema):
                raise _fail("I-19", "A record value breaks its declared shape")
            for record, version in effect.reads:
                read = self.resources.get(record)
                if read is None or read.version != version:
                    raise _fail("I-17", "A custom read names a stale version")

    def _message(self, effect: MessageSent, sequence: int) -> None:
        """I-7: a message goes to the channel's active readers at send."""
        readers = self.readers.get(effect.channel_id, set[str]())
        mask = sum(1 << self.positions[item] for item in readers)
        sender = str(effect.sender)
        waiting = mask & ~(1 << self.positions[sender])
        self.messages[sequence] = (effect.channel_id, sender, mask, waiting)
        self.sent.add(sequence)
        self._release(sequence)

    def _access(
        self, effect: AccessChanged, actor: str | None, action: Action | None
    ) -> None:
        holder = str(effect.holder)
        key = (holder, effect.resource_id, effect.right)
        if effect.from_status is None:
            if key in self.open:
                raise _fail("I-3", "A holder has two open rows for one right")
            if effect.row_id in self.rows:
                raise _fail("I-3", "An access row ID was reused")
            row = _Row(
                holder,
                effect.resource_id,
                effect.right,
                effect.to_status.value,
                None if effect.grantor is None else str(effect.grantor),
                effect.parent_row,
                effect.cause.value,
            )
            self.rows[effect.row_id] = row
            self.open[key] = effect.row_id
            if effect.parent_row is not None:
                self.children.setdefault(effect.parent_row, []).append(effect.row_id)
            if effect.cause.value == "share":
                self._no_amplification(effect, actor)
        else:
            row = self.rows.get(effect.row_id)
            if row is None or row.status != effect.from_status.value:
                raise _fail("I-5", "An access change names another row state")
            if effect.to_status.value == "revoked" and actor is not None:
                self._may_revoke(row, effect, actor, action)
            row.status = effect.to_status.value
            row.cause = effect.cause.value
            if row.status == "revoked":
                self.open.pop(key, None)
        self.touched.add(effect.row_id)
        if effect.right == "read":
            readers = self.readers.setdefault(effect.resource_id, set())
            if effect.to_status.value == "active":
                readers.add(holder)
            else:
                readers.discard(holder)
        if effect.to_status.value != "revoked" and not self._in_ceiling(
            holder, effect.resource_id, effect.right
        ):
            raise _fail("I-3", "An open access row exceeds its ceiling")

    def _in_ceiling(self, holder: str, resource: str, right: str) -> bool:
        """I-3: whether the resource's ceiling names the holder for the right."""
        assert self.index is not None
        refs = self.ceilings.get(resource, {}).get(right, ())
        return self.index.covers(refs, ParticipantId(UUID(holder)))

    def _no_amplification(self, effect: AccessChanged, actor: str | None) -> None:
        """I-4: a grant copies a right that the grantor holds, with share."""
        grantor = None if effect.grantor is None else str(effect.grantor)
        if grantor is None or grantor != actor:
            raise _fail("I-4", "A shared row names another grantor")
        if not self._active(grantor, effect.resource_id, "share"):
            raise _fail("I-4", "A grantor shared without the share right")
        parent = self.open.get((grantor, effect.resource_id, effect.right))
        if parent is None or parent != effect.parent_row:
            raise _fail("I-4", "A shared row is not derived from the grantor's row")
        if self.rows[parent].status != "active":
            raise _fail("I-4", "A grantor shared a right that is not active")

    def _may_revoke(
        self, row: _Row, effect: AccessChanged, actor: str, action: Action | None
    ) -> None:
        if action is None:
            return
        cause = effect.cause.value
        resource = self.resources[row.resource]
        if cause == "revoke" and resource.owner != actor:
            parent = row.parent
            while parent is not None:
                ancestor = self.rows[parent]
                if ancestor.holder == actor:
                    return
                parent = ancestor.parent
            raise _fail("I-6", "A revocation outside the actor's grant chain")
        if cause == "decline" and row.status != "pending":
            raise _fail("I-6", "A decline changed an active row")

    def _cascade_complete(self) -> None:
        """I-5: no open row derives from a revoked row.

        Only the rows that this batch revoked or opened can break the rule,
        so the check reads their children and parents, not every row.
        """
        for row_id in self.touched:
            row = self.rows[row_id]
            if row.status == "revoked":
                if any(
                    self.rows[child].status != "revoked"
                    for child in self.children.get(row_id, ())
                ):
                    raise _fail("I-5", "An open row derives from a revoked row")
            elif row.parent is not None and self.rows[row.parent].status == "revoked":
                raise _fail("I-5", "An open row derives from a revoked row")
        self.touched.clear()

    def _charge(self, effect: UsageCharged) -> None:
        key = (
            f"scope:{effect.scope_id}"
            if effect.scope_id is not None
            else f"factory:{effect.factory_id}:{effect.creator}"
        )
        for name, delta in effect.counters.items():
            self.usage[key][name] += delta

    def _worker(self, effect: WorkerRequested) -> None:
        """I-16: inherited documents are existing versions, pinned at request."""
        for document, version in effect.documents:
            resource = self.resources.get(document)
            if resource is None or resource.kind != "document":
                raise _fail("I-16", "A worker inherits an absent document")
            if not 0 <= version <= resource.version:
                raise _fail("I-16", "A worker inherits a version that did not exist")

    def _check_usage(self) -> None:
        """I-11: counters equal the counts that effects imply, within limits."""
        spec = self._require()
        for key, count in self.created.items():
            if self.usage[key]["created"] != count:
                raise _fail("I-11", "A factory creation counter differs from creations")
        factories = {item.factory_id: item for item in spec.factories}
        for key, counters in self.usage.items():
            if key.startswith("factory:"):
                factory = factories.get(key.split(":")[1])
                limit = getattr(factory, "max_per_creator", None)
                if limit is not None and counters["created"] > limit:
                    raise _fail("I-11", "A creator exceeded its creation limit")
        for scope in spec.scopes:
            counters = self.usage[f"scope:{scope.scope_id}"]
            for name, value in counters.items():
                limit = getattr(scope, f"max_{name}")
                if value < 0 or (limit is not None and value > limit):
                    raise _fail("I-11", f"Scope counter {name} is outside its limit")
            if counters["live_channels"] != self.live_channels[scope.scope_id]:
                raise _fail("I-11", "Live channel counter differs from open channels")

    # Deliveries

    def _delivery(self, record: ViewRecord) -> None:
        """I-7 and I-8: deliveries are covered by read rights, once each."""
        participant = str(record.participant_id)
        bit = 1 << self.positions[participant]
        self._kept(record)
        for sequence, slot, kind, ref in record.delivered:
            if kind == "result":
                self._single(
                    self.actors, sequence, participant, sequence in self.answered
                )
            elif kind == "notice":
                key = (sequence, ref)
                self._single(
                    self.notices, key, participant, key in self.notices_delivered
                )
                self.notices_delivered.add(key)
            elif kind in {"message", "history_message"}:
                key = sequence if kind == "message" else ref
                message = self.messages.get(key)
                if message is None and kind == "message" and key in self.sent:
                    # Every recipient already has it: this delivery is a
                    # repeat, or it goes to a participant outside the audience.
                    raise _fail(
                        "I-8", "A message was delivered after its last recipient"
                    )
                if message is None:
                    raise _fail("I-7", "A delivered message does not exist")
                channel, sender, mask, waiting = message
                if kind == "message":
                    if not mask & bit or participant == sender:
                        raise _fail("I-7", "A message went outside its audience")
                    if not waiting & bit:
                        raise _fail("I-8", "An entry was delivered twice")
                    self.messages[key] = (channel, sender, mask, waiting & ~bit)
                else:
                    entry = (participant, sequence, slot)
                    if entry in self.history_delivered:
                        raise _fail("I-8", "An entry was delivered twice")
                    self.history_delivered.add(entry)
                if not self._active(participant, channel, "read"):
                    raise _fail("I-7", "A message was delivered without read")
                if self.keep_rounds:
                    self.recent.setdefault(participant, {})[(sequence, slot)] = (
                        record.round,
                        channel,
                    )
                self._release(key)
            else:
                raise _fail("I-7", f"Unknown delivery kind {kind}")

    def _kept(self, record: ViewRecord) -> None:
        """I-8: a view shows again only messages that it received earlier.

        A kept message must come from an earlier view of the same participant,
        within the longest keep window and outside the history window, and the
        participant must still read its channel.
        """
        participant = str(record.participant_id)
        recent = self.recent.setdefault(participant, {})
        for key in [
            key
            for key, (delivered_round, _) in recent.items()
            if delivered_round < record.round - self.keep_rounds
        ]:
            del recent[key]
        if not record.kept:
            return
        memory = self._require().memory_rounds
        if not self.keep_rounds or memory is None:
            raise _fail("I-8", "A view shows kept messages without a keep window")
        for sequence, slot, kind, _ in record.kept:
            found = recent.get((sequence, slot))
            if kind not in {"message", "history_message"} or found is None:
                raise _fail("I-8", "A kept message was not delivered earlier")
            delivered_round, channel = found
            if not (
                record.round - self.keep_rounds
                <= delivered_round
                < record.round - memory
            ):
                raise _fail("I-8", "A kept message is outside its keep window")
            if not self._active(participant, channel, "read"):
                raise _fail("I-7", "A kept message was shown without read")

    def _single[Key](
        self, waiting: dict[Key, str], key: Key, participant: str, issued: bool
    ) -> None:
        """Check the one delivery of a result or a notice."""
        recipient = waiting.pop(key, None)
        if recipient is None and issued:
            raise _fail("I-8", "An entry was delivered twice")
        if recipient != participant:
            raise _fail("I-7", "An entry went to another participant")

    def _release(self, sequence: int) -> None:
        """Forget a message that no recipient waits for and no newcomer reads."""
        channel, _, _, waiting = self.messages[sequence]
        if not waiting and channel not in self.history_channels:
            del self.messages[sequence]
