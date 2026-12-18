"""Derive typed analysis rows from verified world and accounting logs."""

import hashlib
import json
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from mase.analysis.diffs import line_changes
from mase.analysis.io import TableManifest, TableWriter
from mase.analysis.rows import (
    AccessRow,
    ActionRow,
    ActivityRow,
    DeliveryRow,
    DispatchRow,
    DocumentRow,
    DueRow,
    InterventionRow,
    MessageRow,
    NoticeRow,
    ParticipantRow,
    RecordRow,
    RoundRow,
    RunTables,
    TableRow,
    TurnRow,
)
from mase.encoding import JsonValue, canonical_bytes, parse_json
from mase.evidence import VerifiedWorld
from mase.evidence_types import (
    evidence_array,
    evidence_integer,
    evidence_model,
    evidence_object,
    evidence_text,
)
from mase.provider_protocol import ProtocolError, parse_response
from mase.provider_schemas import ProviderAccount, input_tokens, usage_contribution
from mase.references import action_label
from mase.schemas import (
    Action,
    ExecutionSpec,
    Outcome,
    Result,
    ViewRecord,
    intervention_targets,
)
from mase.verify.accounting import VerifiedAccounting
from mase.world.effects import DocumentChanged


def _text(value: JsonValue) -> str:
    return (
        value
        if isinstance(value, str)
        else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    )


@dataclass(frozen=True, slots=True)
class _Request:
    """Hold what a turn row needs from one request, without its bodies."""

    dispatch_id: str
    step: int
    usage: tuple[int, int, int, int]
    unpriced: bool
    duration_ms: float
    response_digest: str | None


@dataclass(frozen=True, slots=True)
class _ProviderIndex:
    accounts: Mapping[str, ProviderAccount]
    by_turn: dict[tuple[str, int], list[_Request]]
    accounting: VerifiedAccounting | None

    def answers(
        self, participant: str, records: Sequence[_Request], target_key: str
    ) -> dict[str, tuple[str, dict[str, str]]]:
        """Read reply text and call targets for the current turn only.

        `target_key` is the shown name of the `target` parameter.
        """
        account = self.accounts.get(participant)
        if account is None or self.accounting is None:
            return {}
        answers: dict[str, tuple[str, dict[str, str]]] = {}
        for record in records:
            if record.response_digest is None:
                continue
            try:
                response = parse_response(
                    self.accounting.body(record.response_digest), account.target
                )
            except (KeyError, ProtocolError):
                continue
            answers[record.dispatch_id] = (
                response.text,
                _call_targets(response.calls, target_key),
            )
        return answers


def _provider_index(accounting: VerifiedAccounting | None) -> _ProviderIndex:
    """Index request metadata; defer response bodies until their turn is read."""
    accounts: dict[str, ProviderAccount] = {}
    by_turn: dict[tuple[str, int], list[_Request]] = defaultdict(list)
    if accounting is None:
        return _ProviderIndex(accounts, by_turn, accounting)
    for event in accounting.events():
        if event["kind"] == "account.configured":
            account = evidence_model(
                ProviderAccount, evidence_object(event["payload"])["account"]
            )
            accounts[str(account.participant_id)] = account
    for record in accounting.iter_records():
        by_turn[str(record.participant_id), record.round].append(
            _Request(
                str(record.dispatch_id),
                record.step,
                usage_contribution(record),
                record.cost_nanodollars is None
                and record.state.value in {"completed", "unknown", "rejected"},
                record.duration_ms or 0,
                record.response_digest,
            )
        )
    return _ProviderIndex(accounts, by_turn, accounting)


def _call_targets(calls: Sequence[Any], target_key: str) -> dict[str, str]:
    """Return the target that each parsed call names, where it names one."""
    targets: dict[str, str] = {}
    for call in calls:
        encoded = call.arguments.encode("utf-8")
        try:
            arguments = parse_json(encoded, max_bytes=max(1, len(encoded)))
        except ValueError:
            continue
        if isinstance(arguments, dict):
            target = arguments.get(target_key)
            if isinstance(target, str):
                targets[call.call_id] = target
    return targets


class _Projection:
    """Own mutable row and version state for one pass over the verified events."""

    def __init__(
        self,
        spec: ExecutionSpec,
        provider: _ProviderIndex,
        sink: Callable[[str, TableRow], None] | None = None,
    ) -> None:
        self.spec = spec
        self.provider = provider
        self.protocol_diagnostics: dict[str, tuple[str, str]] = {}
        self.sink = sink
        self.names = {
            str(item.participant_id): item.name for item in self.spec.participants
        }
        self.label: dict[str, str] = {}
        self.versions: dict[str, int] = {}
        self.version_events: dict[tuple[str, int], int] = {}
        self.text_versions: dict[str, str] = {}
        # Channel -> holders of an active read row.
        self.readers: dict[str, dict[str, None]] = {}
        self.position = {
            str(item.participant_id): index
            for index, item in enumerate(self.spec.participants)
        }
        self.rounds: list[RoundRow] = []
        self.actions: list[ActionRow] = []
        self.messages: list[MessageRow] = []
        self.deliveries: list[DeliveryRow] = []
        self.documents: list[DocumentRow] = []
        self.records: list[RecordRow] = []
        # Due record writes: the plan, and the first committed write of each.
        self.due_plan = self.spec.due_writes()
        self.due_written: dict[tuple[int, str], int] = {}
        self.access: list[AccessRow] = []
        self.turns: list[TurnRow] = []
        self.notices: list[NoticeRow] = []
        self.activity: list[ActivityRow] = []
        self.interventions: list[InterventionRow] = []
        self.notice_positions: dict[tuple[int, int], int] = {}
        self.positions: dict[tuple[int, str], int] = defaultdict(int)
        self.world_actions: dict[tuple[int, str], int] = defaultdict(int)
        self.ordinal = 0
        self.action_positions: dict[str, int] = {}
        self.current_round = 0
        self.active_from: dict[str, tuple[int, str | None] | None] = {}
        self.active_state: dict[str, bool] = {}
        self.worker_activations: dict[str, str] = {}
        self.participant_index = self.spec.participant_index()
        for participant in self.spec.participants:
            identity = str(participant.participant_id)
            self.active_state[identity] = participant.active
            self.active_from[identity] = (0, None) if participant.active else None
        index = self.participant_index
        self.planned_participation = {
            (change.at_round, str(target), change.active)
            for change in self.spec.interventions
            if change.kind == "participant.active"
            for target in intervention_targets(index, change)
        }
        self.planned_context = {
            (change.at_round, str(target))
            for change in self.spec.interventions
            if change.kind == "context.reset"
            for target in intervention_targets(index, change)
        }
        self.planned_access = {
            (change.at_round, str(target), change.resource_id, right)
            for change in self.spec.interventions
            if change.kind == "access.change"
            for target in intervention_targets(index, change)
            for right in change.rights
        }

    def event(self, event: dict[str, JsonValue]) -> None:
        kind = evidence_text(event["kind"])
        sequence = evidence_integer(event["sequence"])
        payload = evidence_object(event["payload"])
        actor: str | None = None
        action_name = "initial"
        if kind == "round.started":
            self.current_round = evidence_integer(payload["round"])
            # Action positions count within a round; earlier rounds are done.
            self.positions.clear()
            self.world_actions.clear()
            self._emit(
                "rounds",
                RoundRow(
                    self.current_round,
                    sequence,
                    tuple(
                        evidence_text(item) for item in evidence_array(payload["order"])
                    ),
                ),
            )
        elif kind == "action":
            actor, action_name = self.action(payload, sequence)
        elif kind == "observation.delivered":
            self.delivery(payload, sequence)
        elif kind in {
            "decision.completed",
            "decision.failed",
            "decision.unknown",
            "decision.interrupted",
        }:
            self.decision(kind, payload, sequence)
        for index, raw in enumerate(evidence_array(payload.get("effects", []))):
            effect = evidence_object(raw)
            self.activity_effect(effect, sequence)
            self.resource_effect(effect, sequence, actor, action_name, index)

    def _emit(self, table: str, row: TableRow) -> None:
        if self.sink is not None:
            self.sink(table, row)
        else:
            cast(list[TableRow], getattr(self, table)).append(row)

    def action(self, payload: dict[str, JsonValue], sequence: int) -> tuple[str, str]:
        action = evidence_model(Action, payload["action"])
        result = evidence_model(Result, payload["result"])
        actor, action_name = (str(action.participant_id), action.name)
        key = (result.round, actor)
        before = self.versions.get(action.target)
        after = before
        for raw in evidence_array(payload["effects"]):
            effect = evidence_object(raw)
            if effect.get("resource_id") == action.target and effect["kind"] in {
                "record.changed",
                "document.changed",
            }:
                after = evidence_integer(effect["version"])
        if result.outcome is Outcome.COMMITTED and action.target in self.due_plan.get(
            action.participant_id, {}
        ).get(result.round, ()):
            self.due_written.setdefault((result.round, action.target), sequence)
        position = self.action_positions.pop(str(action.action_id), self.positions[key])
        # The actor's world actions in this round, as the engine numbers them.
        self.world_actions[key] += 1
        self.ordinal = self.world_actions[key]
        self._emit(
            "actions",
            ActionRow(
                result.round,
                position,
                actor,
                self.names[actor],
                str(action.action_id),
                action.name,
                self.label.get(action.target, action.target),
                result.outcome.value,
                result.reason,
                before,
                after,
                sequence,
            ),
        )
        self.positions[key] += 1
        return actor, action_name

    def delivery(self, payload: dict[str, JsonValue], sequence: int) -> None:
        view = evidence_model(ViewRecord, payload)
        participant = str(view.participant_id)
        for item_kind, pins in (("record", view.records), ("document", view.documents)):
            for identity, version in pins:
                self._emit(
                    "deliveries",
                    DeliveryRow(
                        view.round,
                        sequence,
                        participant,
                        self.names[participant],
                        item_kind,
                        self.label.get(identity, identity),
                        version,
                        self.version_events.get((identity, version)),
                    ),
                )
        # A kept message is shown again in a later round; its row kind starts
        # with "kept_" so that it is not counted as a new delivery.
        entries = (
            *((entry, entry[2]) for entry in view.delivered),
            *((entry, f"kept_{entry[2]}") for entry in view.kept),
        )
        for (source, _slot, entry_kind, reference), item_kind in entries:
            item = str(reference if entry_kind == "history_message" else source)
            if item_kind == "notice":
                notice_index = self.notice_positions.get((source, reference))
                if notice_index is not None:
                    prior = self.notices[notice_index]
                    item = prior.notice
                    self.notices[notice_index] = NoticeRow(
                        prior.round,
                        prior.sequence,
                        prior.recipient_id,
                        prior.notice,
                        prior.fields_json,
                        view.round,
                        sequence,
                    )
            self._emit(
                "deliveries",
                DeliveryRow(
                    view.round,
                    sequence,
                    participant,
                    self.names[participant],
                    item_kind,
                    item,
                    None,
                    source,
                ),
            )

    def decision(self, kind: str, payload: dict[str, JsonValue], sequence: int) -> None:
        participant = evidence_text(payload["participant_id"])
        round_number = evidence_integer(payload["round"])
        # An interrupted turn can later use the same retained requests.
        records = (
            self.provider.by_turn.get((participant, round_number), [])
            if kind == "decision.interrupted"
            else self.provider.by_turn.pop((participant, round_number), [])
        )
        answers = self.provider.answers(
            participant, records, self.spec.view.words.get("target", "target")
        )
        targets = {key: value[1] for key, value in answers.items()}
        turn = evidence_object(payload.get("turn", {}))
        steps = evidence_array(turn.get("steps", []))
        reads = refused = accepted = 0
        for raw in steps:
            step = evidence_object(raw)
            for entry in evidence_array(step.get("diagnostics", [])):
                diagnostic = evidence_object(entry)
                self.protocol_diagnostics[evidence_text(diagnostic["dispatch_id"])] = (
                    evidence_text(diagnostic["code"]),
                    evidence_text(diagnostic["path"]),
                )
            for call_raw in evidence_array(step.get("calls", [])):
                call = evidence_object(call_raw)
                if call["status"] == "read":
                    reads += 1
                    identity = evidence_text(call["resource_id"])
                    version = evidence_integer(call["version"])
                    self._emit(
                        "deliveries",
                        DeliveryRow(
                            round_number,
                            sequence,
                            participant,
                            self.names[participant],
                            "read",
                            self.label.get(identity, identity),
                            version,
                            self.version_events.get((identity, version)),
                        ),
                    )
                elif call["status"] == "accepted":
                    self.action_positions[evidence_text(call["action_id"])] = (
                        accepted + refused
                    )
                    accepted += 1
                elif call["status"] in {"refused", "unfinished"}:
                    call_id = evidence_text(call["call_id"])
                    target = next(
                        (
                            targets[dispatch_id][call_id]
                            for dispatch_id in map(
                                evidence_text,
                                reversed(evidence_array(step.get("dispatches", []))),
                            )
                            if call_id in targets.get(dispatch_id, {})
                        ),
                        "",
                    )
                    self._emit(
                        "actions",
                        ActionRow(
                            round_number,
                            accepted + refused,
                            participant,
                            self.names[participant],
                            None,
                            evidence_text(call["tool"]),
                            target,
                            "refused",
                            evidence_text(call.get("reason", "unfinished")),
                            None,
                            None,
                            sequence,
                            call_id,
                        ),
                    )
                    refused += 1
        if not steps:
            accepted = len(evidence_array(payload.get("actions", [])))
        totals = [item.usage for item in records]
        completed_steps = {
            evidence_integer(evidence_object(item)["step"])
            for item in steps
            if evidence_object(item).get("complete") is True
        }
        replies = [
            answers[item.dispatch_id][0]
            for item in records
            if item.step in completed_steps and item.dispatch_id in answers
        ]
        self._emit(
            "turns",
            TurnRow(
                round_number,
                participant,
                self.names[participant],
                kind.split(".")[-1],
                evidence_text(turn.get("ended", "")),
                len(steps),
                reads,
                accepted,
                refused,
                sum(item[1] for item in totals),
                sum(item[2] for item in totals),
                sum(item[3] for item in totals),
                sum(item.unpriced for item in records),
                sum(item.duration_ms for item in records),
                "\n".join(text for text in replies if text),
                sequence,
                sum(item.usage[3] for item in records if item.unpriced),
            ),
        )

    def activity_effect(self, effect: dict[str, JsonValue], sequence: int) -> None:
        effect_kind = evidence_text(effect["kind"])
        if effect_kind == "worker.activated":
            self.worker_activations[evidence_text(effect["worker"])] = evidence_text(
                effect["activation_id"]
            )
        elif effect_kind == "participant.active":
            participant_id = evidence_text(effect["participant"])
            is_active = effect["active"] is True
            if (
                self.current_round,
                participant_id,
                is_active,
            ) in self.planned_participation:
                self._emit(
                    "interventions",
                    InterventionRow(
                        self.current_round,
                        sequence,
                        "participant.active",
                        participant_id,
                        is_active,
                        None,
                        None,
                        None,
                        None,
                    ),
                )
            if is_active != self.active_state.get(participant_id, False):
                if is_active:
                    self.active_from[participant_id] = (
                        self.current_round,
                        self.worker_activations.get(participant_id),
                    )
                else:
                    interval = self.active_from.get(participant_id)
                    if interval is not None:
                        self._emit(
                            "activity",
                            ActivityRow(
                                participant_id,
                                self.names[participant_id],
                                interval[0],
                                self.current_round,
                                interval[1],
                            ),
                        )
                    self.active_from[participant_id] = None
                    self.worker_activations.pop(participant_id, None)
                self.active_state[participant_id] = is_active
        elif effect_kind == "context.cleared":
            participant_id = evidence_text(effect["participant"])
            marker = (self.current_round, participant_id)
            if marker in self.planned_context:
                self._emit(
                    "interventions",
                    InterventionRow(
                        self.current_round,
                        sequence,
                        "context.reset",
                        participant_id,
                        None,
                        None,
                        None,
                        effect.get("replace_shown") is True,
                        None
                        if effect.get("shown") is None
                        else tuple(
                            evidence_text(item)
                            for item in evidence_array(effect["shown"])
                        ),
                    ),
                )
                self.planned_context.remove(marker)
        elif (
            effect_kind == "access.changed"
            and evidence_text(effect["cause"]) == "intervention"
        ):
            participant_id = evidence_text(effect["holder"])
            resource_id = evidence_text(effect["resource_id"])
            right = evidence_text(effect["right"])
            marker = (self.current_round, participant_id, resource_id, right)
            if marker in self.planned_access:
                self._emit(
                    "interventions",
                    InterventionRow(
                        self.current_round,
                        sequence,
                        "access.change",
                        participant_id,
                        evidence_text(effect["to_status"]) == "active",
                        resource_id,
                        right,
                        None,
                        None,
                    ),
                )
                self.planned_access.remove(marker)

    def resource_effect(
        self,
        effect: dict[str, JsonValue],
        sequence: int,
        actor: str | None,
        action_name: str,
        effect_index: int,
    ) -> None:
        effect_kind = evidence_text(effect["kind"])
        if effect_kind == "resource.created":
            identity = evidence_text(effect["resource_id"])
            namespace = effect.get("namespace")
            prefix = f"{self.names[str(namespace)]}/" if namespace is not None else ""
            self.label[identity] = prefix + evidence_text(effect["name"])
            self.versions[identity] = 0
        elif effect_kind in {"record.changed", "document.changed"}:
            identity = evidence_text(effect["resource_id"])
            version = evidence_integer(effect["version"])
            self.versions[identity] = version
            self.version_events[identity, version] = sequence
            author = None if actor is None else self.names[actor]
            if effect_kind == "record.changed":
                self._emit(
                    "records",
                    RecordRow(
                        record=self.label[identity],
                        version=version,
                        round=self.current_round,
                        author=author,
                        action=action_name,
                        sequence=sequence,
                        value=canonical_bytes(effect.get("value")).decode(),
                    ),
                )
            if effect_kind == "document.changed":
                previous = self.text_versions.get(identity, "")
                text = evidence_model(DocumentChanged, effect).applied(previous)
                added, removed = line_changes(previous, text)
                self._emit(
                    "documents",
                    DocumentRow(
                        self.label[identity],
                        version,
                        self.current_round,
                        author,
                        action_name,
                        sequence,
                        added,
                        removed,
                        len(text.encode()),
                        hashlib.sha256(text.encode()).hexdigest(),
                    ),
                )
                self.text_versions[identity] = text
        elif effect_kind == "message.sent":
            sender = evidence_text(effect["sender"])
            channel = evidence_text(effect["channel_id"])
            self._emit(
                "messages",
                MessageRow(
                    self.current_round,
                    sequence,
                    self.label[channel],
                    sender,
                    self.names[sender],
                    # Every active reader at send, except the sender.
                    tuple(
                        sorted(
                            (
                                reader
                                for reader in self.readers.get(channel, {})
                                if reader != sender
                            ),
                            key=self.position.__getitem__,
                        )
                    ),
                    _text(effect["body"]),
                    f"{self.names[sender]}:"
                    f"{action_label(self.current_round, self.ordinal)}",
                ),
            )
        elif effect_kind == "access.changed":
            holder = evidence_text(effect["holder"])
            if effect["right"] == "read":
                readers = self.readers.setdefault(
                    evidence_text(effect["resource_id"]), {}
                )
                if effect["to_status"] == "active":
                    readers[holder] = None
                else:
                    readers.pop(holder, None)
            grantor = effect.get("grantor")
            previous_status = effect.get("from_status")
            self._emit(
                "access",
                AccessRow(
                    self.current_round,
                    sequence,
                    self.label[evidence_text(effect["resource_id"])],
                    holder,
                    self.names[holder],
                    evidence_text(effect["right"]),
                    None if previous_status is None else evidence_text(previous_status),
                    evidence_text(effect["to_status"]),
                    None if grantor is None else self.names[str(grantor)],
                    evidence_text(effect["cause"]),
                ),
            )
        elif effect_kind == "notice":
            notice_index = len(self.notices)
            self.notices.append(
                NoticeRow(
                    self.current_round,
                    sequence,
                    evidence_text(effect["recipient"]),
                    evidence_text(effect["notice"]),
                    canonical_bytes(effect["fields"]).decode(),
                    None,
                    None,
                )
            )
            self.notice_positions[sequence, effect_index] = notice_index

    def _closing(
        self, accounting: VerifiedAccounting | None
    ) -> dict[str, Iterable[TableRow]]:
        """Return the tables that the end of the event stream completes.

        Dispatch rows stream from the accounting log, one record at a time.
        """
        index = self.participant_index
        # Participants still active at the end close their last interval.
        ending = [
            ActivityRow(
                participant_id,
                self.names[participant_id],
                interval[0],
                None,
                interval[1],
            )
            for participant_id, interval in self.active_from.items()
            if interval is not None
        ]
        participants = tuple(
            ParticipantRow(
                str(item.participant_id),
                item.name,
                item.mode.value,
                self.provider.accounts[str(item.participant_id)].target.model
                if str(item.participant_id) in self.provider.accounts
                else None,
                tuple(
                    (
                        name
                        for name, refs in self.spec.groups.items()
                        if item.participant_id in index.resolve(refs)
                    )
                ),
                response_source=self.provider.accounts[str(item.participant_id)].source
                if str(item.participant_id) in self.provider.accounts
                else None,
            )
            for item in self.spec.participants
        )
        dispatches = (
            DispatchRow(
                str(item.dispatch_id),
                item.round,
                str(item.participant_id),
                item.step,
                item.attempt,
                item.state.value,
                input_tokens(item),
                None if item.usage is None else item.usage.output_tokens,
                item.cost_nanodollars,
                item.reserved_cost_nanodollars,
                item.duration_ms,
                item.reason,
                *self.protocol_diagnostics.get(str(item.dispatch_id), (None, None)),
                None if item.usage is None else item.usage.cache_read_tokens,
                None if item.usage is None else item.usage.cache_write_tokens,
                None if item.usage is None else item.usage.reasoning_tokens,
                response_source=self.provider.accounts[str(item.participant_id)].source,
            )
            for item in (() if accounting is None else accounting.iter_records())
        )
        due = sorted(
            (
                (round_number, record, str(writer))
                for writer, rounds in self.due_plan.items()
                for round_number, records in rounds.items()
                if round_number <= self.current_round
                for record in records
            )
        )
        due_rows = tuple(
            DueRow(
                round_number,
                self.label.get(record, record),
                writer,
                self.names[writer],
                "written" if (round_number, record) in self.due_written else "missed",
                self.due_written.get((round_number, record)),
            )
            for round_number, record, writer in due
        )
        return {
            "participants": participants,
            "activity": ending,
            "due": due_rows,
            "notices": self.notices,
            "dispatches": dispatches,
        }

    def finish(
        self, world: VerifiedWorld, accounting: VerifiedAccounting | None
    ) -> RunTables:
        closing = self._closing(accounting)
        return RunTables(
            world_digest=world.world_digest,
            accounting_digest=None if accounting is None else accounting.digest,
            participants=cast(
                tuple[ParticipantRow, ...], tuple(closing["participants"])
            ),
            activity=(
                *self.activity,
                *cast(tuple[ActivityRow, ...], tuple(closing["activity"])),
            ),
            interventions=tuple(self.interventions),
            rounds=tuple(self.rounds),
            actions=tuple(self.actions),
            messages=tuple(self.messages),
            deliveries=tuple(self.deliveries),
            documents=tuple(self.documents),
            records=tuple(self.records),
            due=cast(tuple[DueRow, ...], tuple(closing["due"])),
            access=tuple(self.access),
            turns=tuple(self.turns),
            dispatches=cast(tuple[DispatchRow, ...], tuple(closing["dispatches"])),
            notices=tuple(self.notices),
        )

    def drain(self, accounting: VerifiedAccounting | None) -> None:
        """Send the tables that the end of the event stream completes to the sink."""
        assert self.sink is not None
        for table, rows in self._closing(accounting).items():
            for row in rows:
                self.sink(table, row)


def _check_pair(world: VerifiedWorld, accounting: VerifiedAccounting | None) -> None:
    if accounting is not None and accounting.world_digest != world.world_digest:
        raise ValueError("Accounting belongs to another world")


def build_tables(
    world: VerifiedWorld, accounting: VerifiedAccounting | None = None
) -> RunTables:
    """Project verified logs into typed rows with their original identities."""
    _check_pair(world, accounting)
    projection = _Projection(world.execution, _provider_index(accounting))
    for event in world.events():
        projection.event(event)
    return projection.finish(world, accounting)


def export_tables(
    world: VerifiedWorld, accounting: VerifiedAccounting | None, directory: Path
) -> TableManifest:
    """Project verified logs into table files, one row at a time.

    Rows go to the files as events produce them. Request metadata and world
    projection state stay indexed; reply text is read one turn at a time.
    Return the published manifest.
    """
    _check_pair(world, accounting)
    writer = TableWriter(
        directory,
        world.world_digest,
        None if accounting is None else accounting.digest,
    )
    try:
        projection = _Projection(
            world.execution, _provider_index(accounting), sink=writer.write
        )
        for event in world.events():
            projection.event(event)
        projection.drain(accounting)
        return writer.publish()
    finally:
        writer.discard()
