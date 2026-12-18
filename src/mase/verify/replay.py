"""Rebuild world state from a log and re-run the world rules on every action.

The replay applies the logged effects to an in-memory state. For each action,
round start, and delivery it recomputes the expected outcome with the same
pure functions that the engine uses, and requires identical results. This
detects storage, ordering, and serialization defects. Defects in the rules
themselves are the task of the independent invariant checks.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from uuid import UUID

from pydantic import BaseModel, ConfigDict, ValidationError

from mase.agents.controlled_protocol import RenderPlan
from mase.checkpoint_types import (
    CHECKPOINT_TIME_TOLERANCE_SECONDS,
    PolicyCheckpoint,
    RunnerCheckpoint,
    participant_state_digest,
)
from mase.declaration import DeclarationReader
from mase.encoding import JsonValue, canonical_bytes, digest, parse_json
from mase.evidence_types import (
    WORLD_EVENT_KINDS,
    InvalidEvidence,
    check_evidence_fields,
    evidence_array,
    evidence_integer,
    evidence_model,
    evidence_object,
    evidence_text,
    same_evidence,
)
from mase.references import message_reference
from mase.run_settings import RunSettings
from mase.schemas import (
    Action,
    ExecutionSpec,
    Outcome,
    ParticipantId,
    ParticipantMode,
    Result,
    ViewRecord,
)
from mase.world import delivery, inbox, rounds, rules
from mase.world.actions import ActionContext, CustomAction
from mase.world.content import (
    MessageEntry,
    NoticeEntry,
    Payload,
    ResultEntry,
    message_payload,
    notice_payload,
    result_entry,
)
from mase.world.content_schema import mismatch
from mase.world.effects import (
    AccessChanged,
    ContextCleared,
    Effect,
    EffectList,
    MessageSent,
    NoticeIssued,
    RecordChanged,
)
from mase.world.order import action_order
from mase.world.results import action_preview
from mase.world.state import MemoryState, ParticipantState, summary


class _LoggedArguments(BaseModel):
    """Stand in for a project's argument model, which the log does not carry."""

    model_config = ConfigDict(extra="forbid")


@dataclass(frozen=True, slots=True, kw_only=True)
class _LoggedAction(CustomAction):
    """Retain tool metadata without executing a project's argument validators."""

    arguments_schema: dict[str, JsonValue]

    def schema(self) -> dict[str, JsonValue]:
        return evidence_object(parse_json(canonical_bytes(self.arguments_schema)))


def _unavailable(
    context: ActionContext, value: JsonValue, arguments: BaseModel, reads: object
) -> JsonValue:
    raise InvalidEvidence("Project code is not loaded during verification.")


def _custom_actions(bindings: dict[str, JsonValue]) -> dict[str, CustomAction]:
    actions: dict[str, CustomAction] = {}
    for name, raw in bindings.items():
        binding = evidence_object(raw)
        actions[name] = _LoggedAction(
            name=name,
            version=evidence_text(binding["version"]),
            apply=_unavailable,
            description=evidence_text(binding["description"]),
            arguments=_LoggedArguments,
            arguments_schema=evidence_object(binding["arguments_schema"]),
            reads=tuple(
                evidence_text(item) for item in evidence_array(binding["reads"])
            ),
        )
    return actions


def _effects(value: JsonValue) -> tuple[Effect, ...]:
    return evidence_model(EffectList, {"effects": value}).effects


def _json(effects: tuple[Effect, ...] | list[Effect]) -> list[JsonValue]:
    return [effect.model_dump(mode="json") for effect in effects]


class WorldReplay:
    """Consume world events in order and check them against the world rules."""

    def __init__(self) -> None:
        self.spec: ExecutionSpec | None = None
        self.declaration = DeclarationReader()
        self.actions: dict[str, JsonValue] = {}
        self.settings: RunSettings | None = None
        self.checkpoint: RunnerCheckpoint | None = None
        self.manifest_digest: str | None = None
        self.policy_states: dict[str, JsonValue] = {}
        self.context: rules.RuleContext | None = None
        self.state: MemoryState | None = None
        # Entries that wait for delivery, by participant and (sequence, slot).
        self.inbox: dict[ParticipantId, dict[tuple[int, int], inbox.Entry]] = {}
        # Payloads of entries that wait for delivery, built as the engine does.
        self.payloads: dict[tuple[int, int, ParticipantId], NoticeEntry] = {}
        self.results: dict[int, ResultEntry] = {}
        self.messages: dict[int, MessageEntry] = {}
        # Messages delivered in each recent round, for channels that keep them.
        self.recent: dict[
            ParticipantId, dict[int, list[tuple[inbox.Entry, Payload]]]
        ] = {}
        # Pending entries that refer to each message. A message leaves memory
        # when none refers to it, unless its channel shows history to newcomers.
        self.message_refs: dict[int, int] = {}
        self.message_count = 0
        # Actions of each participant in the current round, in commit order.
        self.round_actions: dict[str, int] = {}
        self.counted_round = -1
        self.order: tuple[ParticipantId, ...] = ()
        self.status = ""
        self.frozen_digest: str | None = None
        self.counts: dict[str, int] = {}
        # Open decisions by participant: their view and whether they have a plan.
        self.open: dict[str, tuple[str, bool]] = {}

    def _open(self) -> None:
        """Bind the rules once the declaration is complete."""
        spec = self.declaration.spec
        if spec is None:
            return
        self.spec = spec
        self.context = rules.RuleContext.build(spec, _custom_actions(self.actions))
        self.state = MemoryState(
            (
                ParticipantState(
                    participant_id=item.participant_id,
                    active=item.active,
                    shown=item.shown,
                )
                for item in spec.participants
            ),
            self.context.index,
        )
        self.inbox = {item.participant_id: {} for item in spec.participants}
        self.recent = {item.participant_id: {} for item in spec.participants}

    def _require(self) -> tuple[ExecutionSpec, rules.RuleContext, MemoryState]:
        if self.spec is None or self.context is None or self.state is None:
            raise InvalidEvidence("World log must start with its execution.")
        return self.spec, self.context, self.state

    def event(self, event: dict[str, JsonValue]) -> JsonValue:
        """Check one event and return derived view content for deliveries."""
        kind = evidence_text(event["kind"])
        if kind not in WORLD_EVENT_KINDS:
            raise InvalidEvidence(f"Unknown world event: {kind}")
        sequence = evidence_integer(event["sequence"])
        payload = evidence_object(event["payload"])
        self.counts[kind] = self.counts.get(kind, 0) + 1
        if kind == "execution.created":
            if sequence != 1:
                raise InvalidEvidence("Execution creation must be the first event.")
            self.actions = evidence_object(payload["actions"])
            self.declaration.created(payload)
            self._open()
            return None
        if kind == "execution.schedule":
            self.declaration.part(payload)
            self._open()
            return None
        if self.declaration.pending:
            raise InvalidEvidence("Schedule parts must follow the creation event.")
        spec, context, state = self._require()
        if kind == "execution.bound":
            if (
                self.manifest_digest is not None
                or set(payload) != {"manifest_digest"}
                or any(key.startswith("decision.") for key in self.counts)
            ):
                raise InvalidEvidence("Run inputs must be bound once before decisions")
            value = evidence_text(payload["manifest_digest"])
            if len(value) != 64 or any(
                character not in "0123456789abcdef" for character in value
            ):
                raise InvalidEvidence("Run input digest is invalid")
            self.manifest_digest = value
        elif kind == "execution.configured":
            if self.settings is not None or any(
                key.startswith("decision.") for key in self.counts
            ):
                raise InvalidEvidence(
                    "Run settings must be declared once before decisions"
                )
            self.settings = evidence_model(RunSettings, payload)
        elif kind == "execution.resumed":
            if (
                set(payload) != {"round", "unknown_on_resume"}
                or payload["round"] != state.round
                or payload["unknown_on_resume"] not in {"block", "skip"}
            ):
                raise InvalidEvidence("Resume settings are invalid")
        elif kind == "world.initialized":
            logged = _effects(payload["effects"])
            same_evidence(
                _json(logged),
                _json(rounds.initial_effects(context)),
                "Initial world differs from the specification.",
            )
            self._apply(logged, sequence)
        elif kind == "round.started":
            self._round(spec, context, state, payload, sequence)
        elif kind == "observation.delivered":
            return self._delivery(context, state, payload)
        elif kind == "action":
            self._action(context, state, payload, sequence)
        elif kind == "decision.started":
            self.open[evidence_text(payload["participant_id"])] = (
                evidence_text(payload["view_id"]),
                False,
            )
        elif kind == "decision.planned":
            self._planned(spec, state, payload)
        elif kind in _ENDS:
            self._ended(kind, payload, sequence)
        elif kind == "policy.checkpoint":
            if set(payload) != {"participant_id", "checkpoint"}:
                raise InvalidEvidence("Policy checkpoint fields are invalid")
            participant = evidence_text(payload["participant_id"])
            if participant not in {
                str(item.participant_id) for item in spec.participants
            }:
                raise InvalidEvidence("Policy checkpoint names another participant")
            value = evidence_model(PolicyCheckpoint, payload["checkpoint"])
            self.policy_states[participant] = value.model_dump(mode="json")
        elif kind == "execution.checkpoint":
            checkpoint = evidence_model(RunnerCheckpoint, payload)
            previous = self.checkpoint
            if not any(
                item.mode.value in {"live", "controlled"} for item in spec.participants
            ) and (
                checkpoint.accounting_sequence != 0
                or checkpoint.accounting_hash != "0" * 64
                or checkpoint.blocked_dispatches
                or checkpoint.unresolved_accounting
            ):
                raise InvalidEvidence("Scripted checkpoint has provider accounting")
            if (
                checkpoint.execution_id != spec.execution_id
                or (
                    self.manifest_digest is not None
                    and checkpoint.manifest_digest != self.manifest_digest
                )
                or checkpoint.end_round != spec.rounds
                or checkpoint.round != state.round
                or checkpoint.world_sequence != sequence - 1
                or checkpoint.world_hash != event["previous_hash"]
                or checkpoint.controls_digest
                != participant_state_digest(state.participants())
                or checkpoint.remaining_seconds > spec.limits.wall_limit_seconds
                # Each participant's state is logged before its first checkpoint.
                or self.policy_states.keys()
                != {str(item.participant_id) for item in spec.participants}
            ):
                raise InvalidEvidence("Checkpoint differs from its world prefix")
            if previous is not None and (
                checkpoint.manifest_digest != previous.manifest_digest
                or checkpoint.epoch < previous.epoch
                or checkpoint.accounting_sequence < previous.accounting_sequence
                or checkpoint.remaining_seconds
                > previous.remaining_seconds + CHECKPOINT_TIME_TOLERANCE_SECONDS
            ):
                raise InvalidEvidence("Checkpoint history regresses or refunds time")
            self.checkpoint = checkpoint
        elif kind == "context.acknowledged":
            participant = ParticipantId(UUID(evidence_text(payload["participant_id"])))
            if state.participant(participant).pending_reset != payload["reset"]:
                raise InvalidEvidence("Context acknowledgement names another reset.")
            state.acknowledge_reset(participant)
        elif kind == "execution.status":
            self.status = evidence_text(payload["status"])
        elif kind == "execution.frozen":
            if payload.get("state_digest") != digest(summary(state)):
                raise InvalidEvidence("Frozen state digest differs from the replay.")
            self.frozen_digest = evidence_text(payload["state_digest"])
        return None

    def _ended(self, kind: str, payload: dict[str, JsonValue], sequence: int) -> None:
        """Close a decision; a failed or unknown one notifies its participant."""
        participant = evidence_text(payload["participant_id"])
        self.open.pop(participant, None)
        if kind not in {"decision.failed", "decision.unknown"}:
            return
        logged = _effects(payload.get("effects", []))
        same_evidence(
            _json(logged),
            _json(
                (
                    NoticeIssued(
                        recipient=ParticipantId(UUID(participant)),
                        notice="turn_not_processed",
                        fields={"reason": payload.get("reason")},
                    ),
                )
            ),
            "A failed decision has an unexpected notice.",
        )
        self._apply(logged, sequence)
        self._entries(sequence, None, logged)

    def _planned(
        self, spec: ExecutionSpec, state: MemoryState, payload: dict[str, JsonValue]
    ) -> None:
        """Check a controlled plan: once, for an open decision of this round."""
        check_evidence_fields(
            payload, {"participant_id", "view_id", "round", "controller_digest", "plan"}
        )
        participant = evidence_text(payload["participant_id"])
        view_id, planned = self.open.get(participant, ("", True))
        identity = ParticipantId(UUID(participant))
        if (
            planned
            or payload["view_id"] != view_id
            or payload["round"] != state.round
            or spec.participant(identity).mode is not ParticipantMode.CONTROLLED
        ):
            raise InvalidEvidence("A plan belongs to no open controlled decision.")
        try:
            plan = RenderPlan.model_validate_json(
                canonical_bytes(payload["plan"])
            ).checked()
        except (ValidationError, ValueError) as exc:
            raise InvalidEvidence("A controlled plan is invalid.") from exc
        if any(
            action.participant_id != identity
            or action.execution_id != spec.execution_id
            for action in plan.actions
        ):
            raise InvalidEvidence("A planned action has another identity.")
        self.open[participant] = (view_id, True)

    def _apply(self, effects: tuple[Effect, ...], sequence: int) -> None:
        _, _, state = self._require()
        for effect in effects:
            state.apply(effect, sequence)

    def _entries(
        self, sequence: int, actor: ParticipantId | None, effects: tuple[Effect, ...]
    ) -> None:
        _, _, state = self._require()
        for entry in inbox.derive(state, sequence, actor, effects):
            self.inbox[entry.participant][(entry.sequence, entry.slot)] = entry
            message = _message_of(entry)
            if message is not None:
                self.message_refs[message] = self.message_refs.get(message, 0) + 1
            if entry.kind is inbox.EntryKind.NOTICE:
                self.payloads[(entry.sequence, entry.slot, entry.participant)] = (
                    notice_payload(
                        sequence=sequence,
                        round=entry.round,
                        effect=effects[entry.ref].model_dump(mode="json"),
                    )
                )

    def _round(
        self,
        spec: ExecutionSpec,
        context: rules.RuleContext,
        state: MemoryState,
        payload: dict[str, JsonValue],
        sequence: int,
    ) -> None:
        round_number = evidence_integer(payload["round"])
        first = self.counts["round.started"] == 1
        if round_number != (0 if first else state.round + 1):
            raise InvalidEvidence("Rounds must start in order.")
        state.begin_round(round_number)
        logged = _effects(payload["effects"])
        expected: list[Effect] = []
        for step in rounds.ROUND_STEPS:
            group = step(state, context, round_number)
            for effect in group:
                state.apply(effect, sequence)
            expected.extend(group)
        same_evidence(
            _json(logged), _json(expected), "Round changes differ from the rules."
        )
        for effect in logged:
            if isinstance(effect, ContextCleared):
                self._drop_before(effect.participant, round_number)
        if any(isinstance(effect, AccessChanged) for effect in logged):
            state.access_version += 1
        if payload["access_version"] != state.access_version:
            raise InvalidEvidence("Round access version differs from the replay.")
        self.order = action_order(
            (item.participant_id for item in state.participants() if item.active),
            mode=spec.commit_order,
            seed=spec.effective_seed,
            round=round_number,
        )
        if payload["order"] != [str(item) for item in self.order]:
            raise InvalidEvidence("Round order differs from the declared seed.")
        self._entries(sequence, None, logged)

    def _drop_before(self, participant: ParticipantId, round_number: int) -> None:
        for key, entry in tuple(self.inbox[participant].items()):
            if entry.round < round_number:
                self._settle(participant, key)

    def _settle(self, participant: ParticipantId, key: tuple[int, int]) -> None:
        """Remove a delivered or dropped entry and release what only it used."""
        entry = self.inbox[participant].pop(key)
        if entry.kind is inbox.EntryKind.RESULT:
            del self.results[entry.sequence]
        elif entry.kind is inbox.EntryKind.NOTICE:
            del self.payloads[(entry.sequence, entry.slot, entry.participant)]
        message = _message_of(entry)
        if message is None:
            return
        self.message_refs[message] -= 1
        if self.message_refs[message] == 0:
            del self.message_refs[message]
            channel = self.state.channel(entry.channel_id or "") if self.state else None
            if channel is None or not channel.history_for_newcomers:
                del self.messages[message]

    def _payload(self, entry: inbox.Entry) -> Payload:
        if entry.kind is inbox.EntryKind.RESULT:
            return self.results[entry.sequence]
        if entry.kind is inbox.EntryKind.NOTICE:
            return self.payloads[(entry.sequence, entry.slot, entry.participant)]
        sequence = (
            entry.sequence if entry.kind is inbox.EntryKind.MESSAGE else entry.ref
        )
        return self.messages[sequence]

    def _delivery(
        self,
        context: rules.RuleContext,
        state: MemoryState,
        payload: dict[str, JsonValue],
    ) -> JsonValue:
        record = evidence_model(ViewRecord, payload)
        if record.round != state.round:
            raise InvalidEvidence("A view must belong to the current round.")
        participant = record.participant_id
        own = state.participant(participant)
        if not own.active or own.pending_reset is not None:
            raise InvalidEvidence("A view was delivered to an unavailable participant.")
        pending = [entry for _, entry in sorted(self.inbox[participant].items())]
        items = [(entry, self._payload(entry)) for entry in pending]
        built = delivery.deliver_view(
            state,
            context,
            participant,
            items,
            self._kept(context, state, participant, record.round),
        )
        if (
            digest(built.content) != record.content_digest
            or built.records != record.records
            or built.documents != record.documents
            or built.delivered != record.delivered
            or built.dropped != record.dropped
            or built.kept != record.kept
            or record.access_version != state.access_version
        ):
            raise InvalidEvidence("Delivered view differs from the world rules.")
        if context.spec.keep_rounds:
            shown = {item[:2] for item in built.delivered}
            self.recent[participant][record.round] = [
                (entry, payload)
                for entry, payload in items
                if (entry.sequence, entry.slot) in shown
                and entry.kind in {inbox.EntryKind.MESSAGE, inbox.EntryKind.HISTORY}
            ]
        for item in (*built.delivered, *built.dropped):
            self._settle(participant, (item[0], item[1]))
        return built.content

    def _kept(
        self,
        context: rules.RuleContext,
        state: MemoryState,
        participant: ParticipantId,
        round_number: int,
    ) -> list[tuple[inbox.Entry, Payload]]:
        """Return the messages of earlier views that the channels still keep."""
        keep = context.spec.keep_rounds
        memory = context.spec.memory_rounds
        recent = self.recent[participant]
        for past in [item for item in recent if item < round_number - keep]:
            del recent[past]
        if not keep or memory is None:
            return []
        first = state.participant(participant).first_visible_round
        kept: list[tuple[inbox.Entry, Payload]] = []
        for past, items in recent.items():
            for entry, payload in items:
                channel = state.channel(entry.channel_id or "")
                if channel is not None and delivery.keeps(
                    past,
                    round_number,
                    keep_rounds=channel.keep_rounds,
                    memory_rounds=memory,
                    first_visible=first,
                ):
                    kept.append((entry, payload))
        return sorted(kept, key=lambda item: (item[0].sequence, item[0].slot))

    def _custom_effects(
        self,
        context: rules.RuleContext,
        result: Result,
        logged: tuple[Effect, ...],
        expected: rules.Applied,
    ) -> list[Effect]:
        """Check a custom action whose authority and version checks passed.

        Project code decides the value or a refusal; the log keeps the outcome.
        """
        template = _custom_template(expected)
        if result.outcome is not Outcome.COMMITTED:
            if result.outcome not in {Outcome.INVALID, Outcome.EXHAUSTED} or logged:
                raise InvalidEvidence("A refused custom action changed the world.")
            return []
        first = logged[0] if len(logged) == 1 else None
        if (
            not isinstance(first, RecordChanged)
            or (first.resource_id, first.version, first.reads)
            != (template.resource_id, template.version, template.reads)
            or len(canonical_bytes(first.value)) > context.spec.limits.max_record_bytes
            or canonical_bytes(result.details) != canonical_bytes(expected.details)
            or result.created
        ):
            raise InvalidEvidence("Custom action effect breaks the record rules.")
        schema = context.record_schemas.get(first.resource_id)
        if schema is not None and mismatch(first.value, schema) is not None:
            raise InvalidEvidence("Custom action value breaks the record's shape.")
        return [first]

    def _action(
        self,
        context: rules.RuleContext,
        state: MemoryState,
        payload: dict[str, JsonValue],
        sequence: int,
    ) -> None:
        action = evidence_model(Action, payload["action"])
        result = evidence_model(Result, payload["result"])
        logged = _effects(payload["effects"])
        if action.execution_id != context.spec.execution_id or (
            result.execution_id,
            result.participant_id,
            result.action_id,
            result.name,
            result.target,
        ) != (
            action.execution_id,
            action.participant_id,
            action.action_id,
            action.name,
            action.target,
        ):
            raise InvalidEvidence(
                "Result identity differs from its action or execution."
            )
        if result.sequence != sequence or result.round != state.round:
            raise InvalidEvidence("Result sequence or round differs from its event.")
        if result.request_digest != digest(action.model_dump(mode="json")):
            raise InvalidEvidence("Result digest differs from its action.")
        custom = action.name in context.customs
        expected = rules.apply(state, context, action, run_custom=not custom)
        expected_effects: list[Effect] = list(expected.effects)
        if custom and expected.outcome is Outcome.COMMITTED:
            expected_effects = self._custom_effects(context, result, logged, expected)
        elif (result.outcome, result.reason, result.created) != (
            expected.outcome,
            expected.reason,
            expected.created,
        ) or canonical_bytes(result.details) != canonical_bytes(expected.details):
            raise InvalidEvidence("Action result differs from the world rules.")
        same_evidence(
            _json(logged),
            _json(expected_effects),
            "Action effects differ from the world rules.",
        )
        self._apply(logged, sequence)
        if state.round != self.counted_round:
            self.round_actions, self.counted_round = {}, state.round
        actor = str(action.participant_id)
        self.round_actions[actor] = self.round_actions.get(actor, 0) + 1
        if any(isinstance(effect, AccessChanged) for effect in logged):
            state.access_version += 1
        if result.access_version != state.access_version:
            raise InvalidEvidence("Result access version differs from the replay.")
        self.results[sequence] = result_entry(
            result,
            action_preview(action, committed=result.outcome is Outcome.COMMITTED),
        )
        for effect in logged:
            if isinstance(effect, MessageSent):
                self.message_count += 1
                self.messages[sequence] = message_payload(
                    sequence=sequence,
                    message_ref=message_reference(
                        str(action.participant_id), str(action.action_id)
                    ),
                    round=state.round,
                    ordinal=self.round_actions[actor],
                    channel_id=effect.channel_id,
                    sender=str(effect.sender),
                    body=effect.body,
                )
        self._entries(sequence, action.participant_id, logged)


_ENDS = frozenset(
    {
        "decision.completed",
        "decision.failed",
        "decision.unknown",
        "decision.interrupted",
    }
)


def _message_of(entry: inbox.Entry) -> int | None:
    """Return the sequence of the message that an entry delivers, if any."""
    if entry.kind is inbox.EntryKind.MESSAGE:
        return entry.sequence
    if entry.kind is inbox.EntryKind.HISTORY:
        return entry.ref
    return None


def _custom_template(expected: rules.Applied) -> RecordChanged:
    template = expected.effects[0]
    if not isinstance(template, RecordChanged):
        raise InvalidEvidence("A custom action must change its record.")
    return template


def replay(
    events: Iterator[dict[str, JsonValue]],
) -> Iterator[tuple[dict[str, JsonValue], JsonValue]]:
    """Yield each event with the view content that a delivery event implies."""
    world = WorldReplay()
    for event in events:
        yield event, world.event(event)
