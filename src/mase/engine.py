"""Own one local execution: apply actions and retain their effects in SQLite.

The engine authenticates handles, checks identity, idempotency, limits, and
order, runs the pure world rules, and stores their effects with one event in
one transaction. It contains no world rule logic.
"""

import secrets
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import BinaryIO, Literal, Self
from uuid import UUID, uuid4

from mase import decisions
from mase.authoring_errors import AuthoringError, AuthoringReason
from mase.capacity import MAX_EVENT_BYTES
from mase.checkpoint_types import PolicyCheckpoint
from mase.checkpoints import save_policy
from mase.declaration import check_declaration_size, split
from mase.encoding import JsonValue, canonical_bytes, digest, load_stored
from mase.engine_state import SqliteState, store_entries, write_effect
from mase.execution_control import freeze_execution, stop_execution, write_world
from mase.lifecycle import transition
from mase.references import message_reference
from mase.run_settings import RunSettings
from mase.schema_types import ActivationId
from mase.schemas import (
    Action,
    DeliveredView,
    ExecutionSpec,
    ExecutionStatus,
    Outcome,
    ParticipantId,
    Result,
    ViewId,
    ViewRecord,
)
from mase.state_serialization import read_metadata as _meta
from mase.state_serialization import stored_object
from mase.state_serialization import write_metadata as _set_meta
from mase.storage import (
    Store,
    StoreUnavailable,
    append_effects,
    append_event,
    initialize_evidence,
    resolve_evidence_capacity,
    retained_evidence_bytes,
)
from mase.view.model import View, WorldState, view_words, world_state
from mase.view.tools import CheckRefusal, check_call, reserved_parameters
from mase.view.words import TOOL_NAMES
from mase.world import delivery, inbox, rounds, rules
from mase.world.access import READ, STANDARD_RIGHTS, Cause, RowStatus
from mase.world.actions import CustomAction, custom_bindings
from mase.world.content import (
    Payload,
    message_payload,
    notice_payload,
    result_entry,
)
from mase.world.effects import AccessChanged, Effect, EffectList, NoticeIssued
from mase.world.order import action_order
from mase.world.resources import ResourceKind
from mase.world.results import action_preview
from mase.world.state import ParticipantState, summary


class AccessDenied(PermissionError):
    """Report a request that cannot access the execution or stored result."""


class AdmissionClosed(RuntimeError):
    """Report work that cannot enter the current execution phase."""


class LimitExceeded(ValueError):
    """Report a payload or action count above its configured limit."""


@dataclass(frozen=True, slots=True)
class ActorSession:
    participant_id: ParticipantId
    token: str = field(repr=False)
    activation_id: ActivationId | None = None


def _integer(value: JsonValue, name: str = "value") -> int:
    if type(value) is not int:
        raise StoreUnavailable(f"Stored {name} must be an integer.")
    return value


def _next_sequence(connection: sqlite3.Connection) -> int:
    return (
        int(
            connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) FROM events"
            ).fetchone()[0]
        )
        + 1
    )


def _effects_json(effects: Iterable[Effect]) -> list[JsonValue]:
    return [effect.model_dump(mode="json") for effect in effects]


def check_custom_actions(
    spec: ExecutionSpec, actions: tuple[CustomAction, ...]
) -> None:
    """Check that record rights and custom action reads name declared items.

    Run admission calls this before a run folder exists. The engine calls it
    again for direct engine users. Raise `AuthoringError` that names the
    right, the action whose reads name an absent record, or the action whose
    name `view.words` gives to a built-in tool, or the action that declares
    an argument with the shown name of the target or of the expected version.
    """
    names = {action.name for action in actions}
    records = {item.record_id for item in spec.records}
    words = view_words(spec)
    shown_tools = {words.tool(name) for name in TOOL_NAMES} - set(TOOL_NAMES)
    for action in actions:
        if not set(action.reads) <= records:
            raise AuthoringError(AuthoringReason.ABSENT_READ, action.name)
        if action.name in shown_tools:
            raise AuthoringError(AuthoringReason.SHOWN_TOOL_NAME, action.name)
        declared = action.schema().get("properties", {})
        if isinstance(declared, dict) and reserved_parameters(words) & set(declared):
            raise AuthoringError(AuthoringReason.ARGUMENT_NAME, action.name)
    for record in spec.records:
        for rights in (record.access, record.ceiling or {}):
            for right in rights:
                if right not in STANDARD_RIGHTS[ResourceKind.RECORD] | names:
                    raise AuthoringError(AuthoringReason.UNDECLARED_RIGHT, right)


# A message with its action ID and the sender's action number in its round.
# The `actions_by_round` index serves the count.
_MESSAGE_ROWS = (
    "SELECT m.*,a.action_id,"
    "(SELECT COUNT(*) FROM actions b WHERE b.round=a.round"
    " AND b.participant_id=a.participant_id AND b.sequence<=a.sequence) AS ordinal"
    " FROM messages m JOIN actions a ON a.sequence=m.sequence"
)


class Engine:
    """Own one local execution and issue handles to trusted adapters."""

    def __init__(self, store: Store, actions: Iterable[CustomAction] = ()) -> None:
        action_list = tuple(actions)
        self._store = store
        self._sessions: dict[str, tuple[ParticipantId, ActivationId | None]] = {}
        with store.transaction() as connection:
            raw = canonical_bytes(_meta(connection, "spec"))
            self._spec = ExecutionSpec.model_validate_json(raw)
            if _meta(connection, "actions") != custom_bindings(action_list):
                raise ValueError("Custom actions differ from the saved execution.")
        self._customs = {action.name: action for action in action_list}
        self._context = rules.RuleContext.build(self._spec, self._customs)
        self._action_limits = self._spec.action_limits()
        self._due = self._spec.due_writes()

    @classmethod
    def create(
        cls,
        directory: Path,
        spec: ExecutionSpec,
        *,
        actions: Iterable[CustomAction] = (),
    ) -> Self:
        """Create an independent execution in a new private directory."""
        spec = ExecutionSpec.model_validate(spec).model_copy(deep=True)
        action_list = tuple(actions)
        check_custom_actions(spec, action_list)
        custom_bindings(action_list)
        check_declaration_size(spec)
        capacity = resolve_evidence_capacity(
            spec.limits.max_evidence_bytes, directory.parent
        )
        directory.mkdir(mode=0o700)
        store = Store(directory / "execution.sqlite", create=True)
        try:
            return cls.initialize(
                store, spec, actions=action_list, evidence_capacity=capacity
            )
        except Exception:
            store.close()
            raise

    @classmethod
    def initialize(
        cls,
        store: Store,
        spec: ExecutionSpec,
        *,
        actions: Iterable[CustomAction] = (),
        evidence_capacity: int | None = None,
    ) -> Self:
        """Initialize a new caller-owned store and bind its world rules.

        `evidence_capacity` is the resolved capacity of each evidence log.
        None resolves it from the spec and the store's file system.
        """
        spec = ExecutionSpec.model_validate(spec).model_copy(deep=True)
        capacity = (
            resolve_evidence_capacity(spec.limits.max_evidence_bytes, store.path.parent)
            if evidence_capacity is None
            else evidence_capacity
        )
        action_list = tuple(actions)
        check_custom_actions(spec, action_list)
        bindings = custom_bindings(action_list)
        stored, schedule, parts = split(spec)
        context = rules.RuleContext.build(
            spec, {action.name: action for action in action_list}
        )
        effects = rounds.initial_effects(context)
        with store.transaction() as connection:
            spec_data = spec.model_dump(mode="json")
            initialize_evidence(connection, capacity)
            settings: tuple[tuple[str, JsonValue], ...] = (
                ("spec", spec_data),
                ("actions", bindings),
                ("status", ExecutionStatus.READY.value),
                ("round", 0),
                ("access_version", 0),
                ("document_bytes", 0),
                ("round_order", []),
            )
            for key, value in settings:
                _set_meta(connection, key, value)
            connection.executemany(
                "INSERT INTO participants VALUES (?, ?, ?, ?, 0, NULL, NULL)",
                [
                    (
                        str(item.participant_id),
                        position,
                        int(item.active),
                        None
                        if item.shown is None
                        else canonical_bytes(list[JsonValue](item.shown)),
                    )
                    for position, item in enumerate(spec.participants)
                ],
            )
            created: dict[str, JsonValue] = {"spec": stored, "actions": bindings}
            if schedule is not None:
                created["schedule"] = schedule.model_dump(mode="json")
            append_event(connection, "execution.created", created)
            for number, changes in enumerate(parts):
                append_event(
                    connection,
                    "execution.schedule",
                    {"part": number, "changes": changes},
                )
            sequence = _next_sequence(connection)
            for effect in effects:
                write_effect(connection, effect, sequence, 0)
            if (
                append_effects(
                    connection, "world.initialized", {}, _effects_json(effects)
                )
                != sequence
            ):
                raise StoreUnavailable("World event sequence changed.")
            append_event(
                connection,
                "execution.status",
                {"status": ExecutionStatus.READY.value},
            )
        return cls(store, action_list)

    @classmethod
    def open(cls, directory: Path, *, actions: Iterable[CustomAction] = ()) -> Self:
        """Open stored state and require the original custom actions."""
        store = Store(directory / "execution.sqlite")
        try:
            return cls(store, actions)
        except Exception:
            store.close()
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._sessions.clear()
        self._store.close()

    @property
    def spec(self) -> ExecutionSpec:
        """Return an independent copy of the initial specification."""
        return self._spec.model_copy(deep=True)

    @property
    def shared_spec(self) -> ExecutionSpec:
        """Return the engine's specification without a copy.

        Platform components that only read the spec use this, so a large spec
        is not copied once per participant. A caller must not change it.
        """
        return self._spec

    @property
    def status(self) -> ExecutionStatus:
        with self._store.transaction() as connection:
            return ExecutionStatus(str(_meta(connection, "status")))

    @property
    def round(self) -> int:
        with self._store.transaction() as connection:
            return _integer(_meta(connection, "round"))

    @property
    def active_participants(self) -> tuple[ParticipantId, ...]:
        with self._store.transaction() as connection:
            return tuple(
                item.participant_id
                for item in self._state(connection).participants()
                if item.active
            )

    def round_order(self) -> tuple[ParticipantId, ...]:
        """Return the recorded action order of the current round."""
        with self._store.transaction() as connection:
            return self._order(connection)

    def _order(self, connection: sqlite3.Connection) -> tuple[ParticipantId, ...]:
        value = _meta(connection, "round_order")
        if not isinstance(value, list):
            raise StoreUnavailable("Stored round order must be an array.")
        return tuple(ParticipantId(UUID(str(item))) for item in value)

    def pending_context_resets(self) -> tuple[tuple[ParticipantId, int], ...]:
        with self._store.transaction() as connection:
            return tuple(
                (item.participant_id, item.pending_reset)
                for item in self._state(connection).participants()
                if item.active and item.pending_reset is not None
            )

    def acknowledge_context_reset(
        self,
        participant_id: ParticipantId,
        reset: int,
        *,
        checkpoint_state: PolicyCheckpoint | None = None,
    ) -> None:
        with self._store.transaction() as connection:
            self._store.require_runner(connection)
            if _meta(connection, "status") != ExecutionStatus.RUNNING.value:
                raise AdmissionClosed("Context reset acknowledgement is closed.")
            state = self._state(connection).participant(participant_id)
            if not state.active or state.pending_reset != reset:
                raise ValueError("Context reset acknowledgement is unavailable.")
            append_event(
                connection,
                "context.acknowledged",
                {
                    "participant_id": str(participant_id),
                    "round": _integer(_meta(connection, "round")),
                    "reset": reset,
                },
            )
            connection.execute(
                "UPDATE participants SET pending_reset=NULL WHERE participant_id=?",
                (str(participant_id),),
            )
            if checkpoint_state is not None:
                save_policy(connection, str(participant_id), checkpoint_state)

    def bind_run_manifest(self, manifest_digest: str) -> None:
        """Bind immutable application inputs before any participant decision."""
        if len(manifest_digest) != 64 or any(
            value not in "0123456789abcdef" for value in manifest_digest
        ):
            raise ValueError("Run input digest must be SHA-256")
        with self._store.transaction() as connection:
            self._store.require_runner(connection)
            previous = _meta(connection, "run_manifest_digest", required=False)
            if previous is not None:
                if previous != manifest_digest:
                    raise ValueError("Run inputs differ from the retained binding")
                return
            if (
                connection.execute("SELECT 1 FROM decisions LIMIT 1").fetchone()
                is not None
            ):
                raise AdmissionClosed("Run inputs must be bound before decisions")
            _set_meta(connection, "run_manifest_digest", manifest_digest)
            append_event(
                connection, "execution.bound", {"manifest_digest": manifest_digest}
            )

    def configure_run(self, settings: RunSettings) -> None:
        """Bind run settings once and require the same values on recovery."""
        settings = RunSettings.model_validate(settings).model_copy(deep=True)
        value = settings.model_dump(mode="json")
        with self._store.transaction() as connection:
            self._store.require_runner(connection)
            previous = _meta(connection, "run_settings", required=False)
            if previous is not None:
                if previous != value:
                    raise ValueError("Run settings differ from the retained settings")
                return
            if _meta(connection, "status") not in {"ready", "running"}:
                raise AdmissionClosed("Run configuration is closed")
            if (
                connection.execute("SELECT 1 FROM decisions LIMIT 1").fetchone()
                is not None
            ):
                raise AdmissionClosed("Run settings must precede decisions")
            _set_meta(connection, "run_settings", value)
            append_event(connection, "execution.configured", value)

    def record_resume(self, settings: Mapping[str, JsonValue]) -> None:
        """Log that a runner resumed the execution, with its resume settings."""
        with self._store.transaction() as connection:
            self._store.require_runner(connection)
            if _meta(connection, "status") != ExecutionStatus.RUNNING.value:
                raise AdmissionClosed("Only a running execution can resume.")
            append_event(
                connection,
                "execution.resumed",
                {"round": _integer(_meta(connection, "round")), **settings},
            )

    def _state(self, connection: sqlite3.Connection) -> SqliteState:
        """Return the state view of the open transaction for the world rules."""
        return SqliteState(connection, self._context.index)

    def _action_limit(self, participant: ParticipantId) -> int:
        return self._action_limits[participant]

    # Handles

    def bind(self, participant_id: ParticipantId) -> ActorSession:
        """Issue a local handle through the trusted operator interface."""
        if participant_id not in self._context.index:
            raise AccessDenied("Participant is absent from this execution.")
        with self._store.transaction() as connection:
            self._store.require_runner(connection)
            state = self._state(connection).participant(participant_id)
            if not state.active:
                raise AccessDenied("Participant is inactive.")
        token = secrets.token_hex(32)
        self._sessions[token] = (participant_id, state.activation_id)
        return ActorSession(participant_id, token, state.activation_id)

    def _authenticate(self, session: ActorSession) -> str:
        if self._sessions.get(session.token) != (
            session.participant_id,
            session.activation_id,
        ):
            raise AccessDenied("Actor handle is unavailable.")
        return str(session.participant_id)

    def _require_session(
        self, connection: sqlite3.Connection, session: ActorSession
    ) -> None:
        self._store.require_runner(connection)
        state = self._state(connection).participant(session.participant_id)
        if state.activation_id != session.activation_id:
            raise AccessDenied("Actor handle belongs to an earlier activation.")
        if not state.active:
            raise AccessDenied("Participant is inactive.")
        if state.pending_reset is not None:
            raise AdmissionClosed("Participant context reset is pending.")

    # Rounds

    def start(self) -> None:
        with self._store.transaction() as connection:
            self._store.require_runner(connection)
            self._change_status(connection, ExecutionStatus.RUNNING)
            self._start_round(connection, 0)

    def _change_status(
        self, connection: sqlite3.Connection, target: ExecutionStatus
    ) -> None:
        current = ExecutionStatus(str(_meta(connection, "status")))
        transition(current, target)
        _set_meta(connection, "status", target.value)
        append_event(connection, "execution.status", {"status": target.value})

    def _start_round(self, connection: sqlite3.Connection, round_number: int) -> None:
        _set_meta(connection, "round", round_number)
        sequence = _next_sequence(connection)
        effects: list[Effect] = []
        for step in rounds.ROUND_STEPS:
            group = step(self._state(connection), self._context, round_number)
            for effect in group:
                write_effect(connection, effect, sequence, round_number)
            effects.extend(group)
        access_version = self._bump_access(connection, effects)
        state = self._state(connection)
        order = action_order(
            (item.participant_id for item in state.participants() if item.active),
            mode=self._spec.commit_order,
            seed=self._spec.effective_seed,
            round=round_number,
        )
        _set_meta(connection, "round_order", [str(item) for item in order])
        store_entries(
            connection, inbox.derive(state, sequence, None, tuple(effects)), effects
        )
        if (
            append_effects(
                connection,
                "round.started",
                {
                    "round": round_number,
                    "order": [str(item) for item in order],
                    "access_version": access_version,
                },
                _effects_json(effects),
            )
            != sequence
        ):
            raise StoreUnavailable("Round event sequence changed.")

    def _bump_access(
        self, connection: sqlite3.Connection, effects: Iterable[Effect]
    ) -> int:
        version = _integer(_meta(connection, "access_version"))
        if any(isinstance(effect, AccessChanged) for effect in effects):
            version += 1
            _set_meta(connection, "access_version", version)
        return version

    def advance_round(self) -> None:
        with self._store.transaction() as connection:
            self._store.require_runner(connection)
            if _meta(connection, "status") != ExecutionStatus.RUNNING.value:
                raise AdmissionClosed("Execution is not running.")
            current = _integer(_meta(connection, "round"))
            decisions.require_settled(connection, current, len(self._order(connection)))
            if current + 1 >= self._spec.rounds:
                raise LimitExceeded("Round limit reached.")
            self._start_round(connection, current + 1)

    # Views

    def _payloads(
        self, connection: sqlite3.Connection, entries: list[inbox.Entry]
    ) -> list[tuple[inbox.Entry, Payload]]:
        items: list[tuple[inbox.Entry, Payload]] = []
        for entry in entries:
            payload: Payload
            if entry.kind is inbox.EntryKind.RESULT:
                row = connection.execute(
                    "SELECT a.result,e.payload FROM actions a JOIN events e "
                    "ON a.sequence=e.sequence WHERE a.sequence=?",
                    (entry.sequence,),
                ).fetchone()
                result = Result.model_validate_json(row[0])
                action_data = stored_object(load_stored(row[1]))["action"]
                original = Action.model_validate_json(canonical_bytes(action_data))
                payload = result_entry(
                    result,
                    action_preview(
                        original, committed=result.outcome is Outcome.COMMITTED
                    ),
                )
            elif entry.kind is inbox.EntryKind.NOTICE:
                row = connection.execute(
                    "SELECT notice FROM inbox WHERE participant_id=? AND sequence=? "
                    "AND slot=?",
                    (str(entry.participant), entry.sequence, entry.slot),
                ).fetchone()
                payload = notice_payload(
                    sequence=entry.sequence,
                    round=entry.round,
                    effect=stored_object(load_stored(row[0])),
                )
            else:
                sequence = (
                    entry.sequence
                    if entry.kind is inbox.EntryKind.MESSAGE
                    else entry.ref
                )
                row = connection.execute(
                    f"{_MESSAGE_ROWS} WHERE m.sequence=?",
                    (sequence,),
                ).fetchone()
                payload = message_payload(
                    sequence=sequence,
                    message_ref=message_reference(row["sender"], row["action_id"]),
                    round=int(row["round"]),
                    ordinal=int(row["ordinal"]),
                    channel_id=str(row["channel_id"]),
                    sender=str(row["sender"]),
                    body=load_stored(row["body"]),
                )
            items.append((entry, payload))
        return items

    def _entries(
        self,
        connection: sqlite3.Connection,
        participant: str,
        where: str,
        *args: object,
    ) -> list[inbox.Entry]:
        return [
            inbox.Entry(
                ParticipantId(UUID(str(row["participant_id"]))),
                int(row["sequence"]),
                int(row["slot"]),
                inbox.EntryKind(str(row["kind"])),
                int(row["round"]),
                None if row["channel_id"] is None else str(row["channel_id"]),
                int(row["ref"]),
            )
            for row in connection.execute(
                f"SELECT * FROM inbox WHERE participant_id=? AND {where} "
                "ORDER BY sequence, slot",
                (participant, *args),
            )
        ]

    def _entries_by_key(
        self,
        connection: sqlite3.Connection,
        participant: str,
        keys: Iterable[tuple[int, int]],
        round_number: int,
    ) -> list[inbox.Entry]:
        """Read the inbox entries that a view names, by primary key, in order.

        The cost follows the view, not the participant's whole history. Raise
        `StoreUnavailable` when a key repeats or names no entry up to the round.
        """
        entries: list[inbox.Entry] = []
        seen: set[tuple[int, int]] = set()
        for sequence, slot in sorted(keys):
            if (sequence, slot) in seen:
                raise StoreUnavailable("A view lists one delivered entry twice.")
            seen.add((sequence, slot))
            found = self._entries(
                connection,
                participant,
                "sequence=? AND slot=? AND round<=?",
                sequence,
                slot,
                round_number,
            )
            if not found:
                raise StoreUnavailable("A delivered entry is absent.")
            entries.append(found[0])
        return entries

    def _build(
        self,
        connection: sqlite3.Connection,
        participant: ParticipantId,
        entries: list[inbox.Entry],
        kept: list[inbox.Entry] | None = None,
    ) -> delivery.Delivery:
        return delivery.deliver_view(
            self._state(connection),
            self._context,
            participant,
            self._payloads(connection, entries),
            self._payloads(connection, kept or []),
        )

    def _kept(
        self,
        connection: sqlite3.Connection,
        participant: ParticipantId,
        round_number: int,
    ) -> list[inbox.Entry]:
        """Return the messages of earlier views that the channels still keep.

        Only views from rounds inside the longest keep window are read.
        """
        keep = self._spec.keep_rounds
        memory = self._spec.memory_rounds
        if not keep or memory is None:
            return []
        state = self._state(connection)
        first = state.participant(participant).first_visible_round
        kept: list[inbox.Entry] = []
        for row in connection.execute(
            "SELECT envelope FROM views WHERE participant_id=? AND round>=? "
            "AND round<? ORDER BY round",
            (str(participant), max(first, round_number - keep), round_number - memory),
        ):
            record = ViewRecord.model_validate_json(row[0])
            keys = [
                item[:2]
                for item in record.delivered
                if item[2] in {inbox.EntryKind.MESSAGE, inbox.EntryKind.HISTORY}
            ]
            for entry in self._entries_by_key(
                connection, str(participant), keys, record.round
            ):
                channel = state.channel(entry.channel_id or "")
                if channel is not None and delivery.keeps(
                    record.round,
                    round_number,
                    keep_rounds=channel.keep_rounds,
                    memory_rounds=memory,
                    first_visible=first,
                ):
                    kept.append(entry)
        return sorted(kept, key=lambda entry: (entry.sequence, entry.slot))

    def deliver(self, session: ActorSession) -> DeliveredView:
        """Deliver this round's view once and return it again on later calls."""
        participant = self._authenticate(session)
        with self._store.transaction() as connection:
            self._require_session(connection, session)
            if _meta(connection, "status") != ExecutionStatus.RUNNING.value:
                raise AdmissionClosed("View delivery is closed.")
            round_number = _integer(_meta(connection, "round"))
            existing = connection.execute(
                "SELECT envelope FROM views WHERE participant_id=? AND round=?",
                (participant, round_number),
            ).fetchone()
            if existing is not None:
                return self._rebuild(
                    connection, ViewRecord.model_validate_json(existing[0])
                )
            entries = self._entries(connection, participant, "status='pending'")
            # The log keeps references, so a large view is recorded. A provider
            # participant fails its turn when the view exceeds the input guard.
            built = self._build(
                connection,
                session.participant_id,
                entries,
                self._kept(connection, session.participant_id, round_number),
            )
            cut = _next_sequence(connection) - 1
            view = DeliveredView(
                execution_id=self._spec.execution_id,
                participant_id=session.participant_id,
                view_id=ViewId(uuid4()),
                round=round_number,
                cut_sequence=cut,
                access_version=_integer(_meta(connection, "access_version")),
                content=built.content,
            )
            record = ViewRecord(
                execution_id=view.execution_id,
                participant_id=view.participant_id,
                view_id=view.view_id,
                round=round_number,
                cut_sequence=cut,
                access_version=view.access_version,
                content_digest=digest(built.content),
                records=built.records,
                documents=built.documents,
                delivered=built.delivered,
                dropped=built.dropped,
                kept=built.kept,
            )
            data = record.model_dump(mode="json")
            sequence = append_event(connection, "observation.delivered", data)
            connection.execute(
                "INSERT INTO views VALUES (?, ?, ?, ?, ?)",
                (
                    str(view.view_id),
                    participant,
                    round_number,
                    canonical_bytes(data),
                    sequence,
                ),
            )
            for status, keys in (
                ("delivered", built.delivered),
                ("dropped", built.dropped),
            ):
                connection.executemany(
                    "UPDATE inbox SET status=? WHERE participant_id=? AND sequence=? "
                    "AND slot=?",
                    [(status, participant, key[0], key[1]) for key in keys],
                )
            return view

    def _rebuild(
        self, connection: sqlite3.Connection, record: ViewRecord
    ) -> DeliveredView:
        """Rebuild a delivered view from its references and check its digest."""
        entries = self._entries_by_key(
            connection,
            str(record.participant_id),
            [item[:2] for item in (*record.delivered, *record.dropped)],
            record.round,
        )
        kept = self._entries_by_key(
            connection,
            str(record.participant_id),
            [item[:2] for item in record.kept],
            record.round,
        )
        built = self._build(connection, record.participant_id, entries, kept)
        if digest(built.content) != record.content_digest or built.kept != record.kept:
            raise StoreUnavailable("Delivered view differs from its retained digest.")
        return DeliveredView(
            execution_id=record.execution_id,
            participant_id=record.participant_id,
            view_id=record.view_id,
            round=record.round,
            cut_sequence=record.cut_sequence,
            access_version=record.access_version,
            content=built.content,
        )

    def view(self, session: ActorSession, view_id: ViewId) -> DeliveredView:
        """Return a delivered view of the current round."""
        participant = self._authenticate(session)
        with self._store.transaction() as connection:
            row = connection.execute(
                "SELECT envelope FROM views WHERE view_id=? AND participant_id=?",
                (str(view_id), participant),
            ).fetchone()
            if row is None:
                raise AccessDenied("View is unavailable.")
            record = ViewRecord.model_validate_json(row[0])
            if record.round != _integer(_meta(connection, "round")):
                raise AccessDenied("View belongs to an earlier round.")
            return self._rebuild(connection, record)

    def history_view(
        self, participant_id: ParticipantId, round_number: int
    ) -> DeliveredView | None:
        """Return the events of a view delivered in an earlier or current round.

        The content holds messages, results and notices, with result details
        as they were shown. Return None when no view was delivered that round.
        """
        with self._store.transaction() as connection:
            row = connection.execute(
                "SELECT envelope FROM views WHERE participant_id=? AND round=?",
                (str(participant_id), round_number),
            ).fetchone()
            if row is None:
                return None
            record = ViewRecord.model_validate_json(row[0])
            delivered = sorted(record.delivered)
            stored = self._entries_by_key(
                connection,
                str(participant_id),
                [item[:2] for item in delivered],
                round_number,
            )
            # A history view shows each entry as the view recorded it.
            entries = [
                inbox.Entry(
                    entry.participant,
                    entry.sequence,
                    entry.slot,
                    entry.kind,
                    entry.round,
                    entry.channel_id,
                    item[3],
                )
                for entry, item in zip(stored, delivered, strict=True)
            ]
            content = delivery.history(
                self._state(connection),
                participant_id,
                round_number,
                self._payloads(connection, entries),
            )
            return DeliveredView(
                execution_id=record.execution_id,
                participant_id=participant_id,
                view_id=record.view_id,
                round=record.round,
                cut_sequence=record.cut_sequence,
                access_version=record.access_version,
                content=content,
            )

    def participant_state(self, participant_id: ParticipantId) -> ParticipantState:
        """Return a participant's activity, context start, and activation."""
        with self._store.transaction() as connection:
            return self._state(connection).participant(participant_id)

    @property
    def customs(self) -> tuple[CustomAction, ...]:
        """Return the custom actions bound to this execution."""
        return tuple(self._customs.values())

    def version_value(self, resource_id: str, version: int) -> JsonValue:
        """Return a record value or document text at a logged version."""
        with self._store.transaction() as connection:
            return self._state(connection).version_value(resource_id, version)

    def read(self, session: ActorSession, resource_id: str) -> dict[str, JsonValue]:
        """Answer an in-turn read from the round cut. Reads change nothing."""
        self._authenticate(session)
        with self._store.transaction() as connection:
            self._require_session(connection, session)
            round_number = _integer(_meta(connection, "round"))
            if connection.execute(
                "SELECT 1 FROM actions WHERE round=? LIMIT 1", (round_number,)
            ).fetchone():
                raise AdmissionClosed("Reads end when the round's actions begin.")
            state = self._state(connection)
            resource = state.resource(resource_id)
            row = state.row(session.participant_id, resource_id, READ)
            if (
                resource is None
                or resource.kind not in {ResourceKind.RECORD, ResourceKind.DOCUMENT}
                or row is None
                or row.status is not RowStatus.ACTIVE
            ):
                return {
                    "resource_id": resource_id,
                    "status": "refused",
                    "reason": "no_permission",
                }
            key = "text" if resource.kind is ResourceKind.DOCUMENT else "value"
            return {
                "resource_id": resource_id,
                "status": "ok",
                "version": resource.version,
                key: resource.value,
            }

    # Decisions

    def check_call(
        self, session: ActorSession, view: View, action: Action
    ) -> CheckRefusal | None:
        """Check a proposed action against the actor's view of the fixed round."""
        self._authenticate(session)
        if view.participant_id != session.participant_id:
            raise AccessDenied("View belongs to another participant.")
        with self._store.transaction() as connection:
            self._require_session(connection, session)
            return check_call(view, self._state(connection), self._spec, action)

    def begin_decision(self, session: ActorSession, view_id: ViewId) -> None:
        participant = self._authenticate(session)
        with self._store.transaction() as connection:
            if _meta(connection, "status") != ExecutionStatus.RUNNING.value:
                raise AdmissionClosed("Decision admission is closed.")
            self._require_session(connection, session)
            decisions.begin(
                connection,
                participant,
                str(view_id),
                _integer(_meta(connection, "round")),
            )

    def record_plan(
        self,
        session: ActorSession,
        view_id: ViewId,
        plan: JsonValue,
        controller_digest: str,
    ) -> None:
        """Log a controlled participant's plan before its writing request."""
        participant = self._authenticate(session)
        with self._store.transaction() as connection:
            if _meta(connection, "status") != ExecutionStatus.RUNNING.value:
                raise AdmissionClosed("Decision admission is closed.")
            self._require_session(connection, session)
            decisions.record_plan(
                connection,
                participant,
                str(view_id),
                _integer(_meta(connection, "round")),
                plan,
                controller_digest,
            )

    def plan(self, participant_id: ParticipantId, round_number: int) -> JsonValue:
        """Return the logged plan of a controlled decision, or None."""
        with self._store.transaction() as connection:
            return decisions.load_plan(connection, str(participant_id), round_number)

    def complete_decision(
        self,
        session: ActorSession,
        view_id: ViewId,
        actions: tuple[Action, ...],
        *,
        detail: Mapping[str, JsonValue] | None = None,
        checkpoint_state: PolicyCheckpoint | None = None,
    ) -> None:
        """Record the ordered actions of a decision that ended normally."""
        self._end_decision(
            session, view_id, actions, "completed", None, detail, checkpoint_state
        )

    def fail_decision(
        self,
        session: ActorSession,
        view_id: ViewId,
        *,
        status: Literal["failed", "unknown"],
        reason: str,
        actions: tuple[Action, ...] = (),
        detail: Mapping[str, JsonValue] | None = None,
        checkpoint_state: PolicyCheckpoint | None = None,
    ) -> None:
        """Record a decision whose turn failed.

        The decision keeps the actions that the turn accepted before the
        failure. The participant receives a notice in its next view.
        """
        self._end_decision(
            session, view_id, actions, status, reason, detail, checkpoint_state
        )

    @property
    def directory(self) -> Path:
        """Return the folder that holds the execution's store."""
        return self._store.path.parent

    def retained_evidence_bytes(self) -> int:
        """Return the bytes that the world and accounting logs retain."""
        with self._store.transaction() as connection:
            return retained_evidence_bytes(connection)

    def failure_reasons(self) -> tuple[str, ...]:
        """Return the reason codes of all failed and unknown decisions."""
        with self._store.transaction() as connection:
            return decisions.failure_reasons(connection)

    def _end_decision(
        self,
        session: ActorSession,
        view_id: ViewId,
        actions: tuple[Action, ...],
        status: Literal["completed", "failed", "unknown"],
        reason: str | None,
        detail: Mapping[str, JsonValue] | None,
        checkpoint_state: PolicyCheckpoint | None,
    ) -> None:
        with self._store.transaction() as connection:
            self._end(
                connection,
                session,
                view_id,
                actions,
                status,
                reason,
                detail,
                checkpoint_state,
            )

    def _end(
        self,
        connection: sqlite3.Connection,
        session: ActorSession,
        view_id: ViewId,
        actions: tuple[Action, ...],
        status: Literal["completed", "failed", "unknown"],
        reason: str | None,
        detail: Mapping[str, JsonValue] | None,
        checkpoint_state: PolicyCheckpoint | None,
    ) -> None:
        participant = self._authenticate(session)
        if _meta(connection, "status") != ExecutionStatus.RUNNING.value:
            raise AdmissionClosed("Decision completion is closed.")
        self._require_session(connection, session)
        effects: tuple[Effect, ...] = ()
        if status != "completed":
            effects = (
                NoticeIssued(
                    recipient=session.participant_id,
                    notice="turn_not_processed",
                    fields={"reason": reason},
                ),
            )
        sequence = decisions.complete(
            connection,
            participant,
            str(view_id),
            _integer(_meta(connection, "round")),
            self._spec.execution_id,
            actions,
            self._action_limit(session.participant_id),
            detail=dict(detail or {}),
            status=status,
            reason=reason,
            effects=_effects_json(effects) if effects else None,
        )
        if effects:
            store_entries(
                connection,
                inbox.derive(self._state(connection), sequence, None, effects),
                effects,
            )
        if checkpoint_state is not None:
            save_policy(connection, participant, checkpoint_state)

    def decision(
        self, participant_id: ParticipantId, round_number: int
    ) -> dict[str, JsonValue] | None:
        """Return the logged decision event of a participant's turn, or None.

        The payload holds the status, actions, reason and turn detail.
        """
        with self._store.transaction() as connection:
            row = connection.execute(
                "SELECT e.kind, e.payload FROM decisions d JOIN events e "
                "ON e.sequence=d.sequence WHERE d.participant_id=? AND d.round=?",
                (str(participant_id), round_number),
            ).fetchone()
            if row is None:
                return None
            payload = load_stored(row[1])
            if not isinstance(payload, dict):
                raise StoreUnavailable("Decision payload must be an object.")
            return {"kind": str(row[0]), **payload}

    # Actions

    def execute(self, session: ActorSession, action: Action) -> Result:
        participant = self._authenticate(session)
        action = Action.model_validate(action).model_copy(deep=True)
        encoded = canonical_bytes(action.model_dump(mode="json"))
        if len(encoded) > MAX_EVENT_BYTES // 2:
            raise LimitExceeded("Action exceeds the admission byte limit.")
        action = Action.model_validate_json(encoded)
        if (
            action.participant_id != session.participant_id
            or action.execution_id != self._spec.execution_id
        ):
            raise AccessDenied("Action identity differs from the actor handle.")
        action_digest = digest(action.model_dump(mode="json"))
        with self._store.transaction() as connection:
            self._require_session(connection, session)
            previous = connection.execute(
                "SELECT request_digest, result FROM actions "
                "WHERE participant_id=? AND action_id=?",
                (participant, str(action.action_id)),
            ).fetchone()
            if previous is not None:
                if _meta(connection, "status") != ExecutionStatus.RUNNING.value:
                    raise AdmissionClosed("Result delivery is closed.")
                if previous[0] != action_digest:
                    raise ValueError("Action identity has different content.")
                return Result.model_validate_json(previous[1])
            if _meta(connection, "status") != ExecutionStatus.RUNNING.value:
                raise AdmissionClosed("Action admission is closed.")
            round_number = _integer(_meta(connection, "round"))
            count = connection.execute(
                "SELECT COUNT(*) FROM actions WHERE round=? AND participant_id=?",
                (round_number, participant),
            ).fetchone()[0]
            if count >= self._action_limit(session.participant_id):
                raise LimitExceeded("Participant action limit reached.")
            return self._apply(connection, action, action_digest, round_number)

    def _apply(
        self,
        connection: sqlite3.Connection,
        action: Action,
        action_digest: str,
        round_number: int,
    ) -> Result:
        causes = decisions.cause(
            connection,
            action,
            round_number,
            tuple(str(item) for item in self._order(connection)),
        )
        applied = rules.apply(self._state(connection), self._context, action)
        sequence = _next_sequence(connection)
        for effect in applied.effects:
            write_effect(connection, effect, sequence, round_number)
        access_version = self._bump_access(connection, applied.effects)
        result = Result(
            execution_id=action.execution_id,
            participant_id=action.participant_id,
            action_id=action.action_id,
            sequence=sequence,
            name=action.name,
            target=action.target,
            request_digest=action_digest,
            outcome=applied.outcome,
            reason=applied.reason,
            created=applied.created,
            details=applied.details,
            round=round_number,
            caused_by=causes,
            access_version=access_version,
        )
        payload: dict[str, JsonValue] = {
            "action": action.model_dump(mode="json"),
            "result": result.model_dump(mode="json"),
            "effects": _effects_json(applied.effects),
        }
        if append_event(connection, "action", payload) != sequence:
            raise StoreUnavailable("Action event sequence differs from its result.")
        connection.execute(
            "INSERT INTO actions VALUES (?, ?, ?, ?, ?, ?)",
            (
                str(action.participant_id),
                str(action.action_id),
                action_digest,
                round_number,
                sequence,
                canonical_bytes(result.model_dump(mode="json")),
            ),
        )
        store_entries(
            connection,
            inbox.derive(
                self._state(connection),
                sequence,
                action.participant_id,
                applied.effects,
            ),
            applied.effects,
        )
        return result

    # Completion and closure

    def completion_snapshot(self) -> WorldState:
        """Return world state after every decision in the round settles."""
        with self._store.transaction() as connection:
            if self._spec.completion_policy_digest is None:
                raise AdmissionClosed(
                    "No completion policy is bound to this execution."
                )
            if _meta(connection, "status") != ExecutionStatus.RUNNING.value:
                raise AdmissionClosed("Completion snapshot is closed.")
            round_number = _integer(_meta(connection, "round"))
            decisions.require_settled(
                connection, round_number, len(self._order(connection))
            )
            state = self._state(connection)
            resources: list[dict[str, JsonValue]] = []
            channels: list[dict[str, JsonValue]] = []
            for resource_id in state.resource_ids():
                resource = state.resource(resource_id)
                assert resource is not None
                resources.append(
                    {
                        "resource_id": resource_id,
                        "kind": resource.kind.value,
                        "name": resource.name,
                        "version": resource.version,
                        "namespace": None
                        if resource.namespace is None
                        else str(resource.namespace),
                        "media_type": resource.media_type,
                        "value": resource.value,
                    }
                )
                if resource.kind is ResourceKind.CHANNEL and resource.closed is None:
                    readers = state.rows(resource_id, READ)
                    channels.append(
                        {
                            "channel_id": resource_id,
                            "owner": None
                            if resource.owner is None
                            else str(resource.owner),
                            "members": [
                                str(row.holder)
                                for row in readers
                                if row.status is RowStatus.ACTIVE
                            ],
                            "invited": [
                                str(row.holder)
                                for row in readers
                                if row.status is RowStatus.PENDING
                                and row.cause is Cause.INVITE
                            ],
                        }
                    )
            results = tuple(
                Result.model_validate_json(row[0])
                for row in connection.execute(
                    "SELECT result FROM actions WHERE round=? ORDER BY sequence",
                    (round_number,),
                )
            )
            messages = tuple(
                message_payload(
                    sequence=int(row["sequence"]),
                    message_ref=message_reference(row["sender"], row["action_id"]),
                    round=int(row["round"]),
                    ordinal=int(row["ordinal"]),
                    channel_id=str(row["channel_id"]),
                    sender=str(row["sender"]),
                    body=load_stored(row["body"]),
                )
                for row in connection.execute(
                    f"{_MESSAGE_ROWS} WHERE m.round=? ORDER BY m.sequence",
                    (round_number,),
                )
            )
            written = {
                (result.participant_id, result.target)
                for result in results
                if result.outcome is Outcome.COMMITTED
            }
            missed = tuple(
                sorted(
                    record
                    for writer, rounds in self._due.items()
                    for record in rounds.get(round_number, ())
                    if (writer, record) not in written
                )
            )
            return world_state(
                self._spec,
                round_number,
                _next_sequence(connection) - 1,
                resources,
                channels,
                messages,
                results,
                missed,
            )

    def state_summary(self) -> dict[str, JsonValue]:
        with self._store.transaction() as connection:
            return summary(self._state(connection))

    def stop(self, reason: str) -> None:
        stop_execution(self._store, reason)

    def freeze(self) -> str:
        """Freeze the execution and return its world digest."""
        return freeze_execution(self._store)

    def export_world(self, destination: BinaryIO) -> str:
        """Stream the frozen world log and return its world digest."""
        return write_world(self._store, destination)


def logged_effects(value: JsonValue) -> tuple[Effect, ...]:
    """Validate a logged effect list."""
    return EffectList.model_validate_json(canonical_bytes({"effects": value})).effects


__all__ = [
    "AccessDenied",
    "ActorSession",
    "AdmissionClosed",
    "Engine",
    "LimitExceeded",
    "Outcome",
    "logged_effects",
]
