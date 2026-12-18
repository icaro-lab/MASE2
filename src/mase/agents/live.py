"""Run the turn of a model participant: steps, in-turn reads and tool calls.

A turn starts from the delivered view. Each step sends one request that the
pure builder derives from retained data. Every function call gets an output
in the next step: a read answers from the round's fixed state, and an action
is accepted up to the action limit and queued. With `view.check_calls`, an
action that the view shows the world would refuse is refused in the turn.
The world applies queued actions after every participant's turn ends. The
turn ends when the model replies without a function call, when a response is
incomplete, or at the step limit. A response that would end the turn without
an output the protocol needs is sent again: an empty first response within
`empty_response_retries`, and a missing due write within `answer_retries`.
The turn keeps the actions accepted in its complete steps, whatever ends it.

History comes from the world log and the accounting records. The policy
keeps the turns of its memory window only so that it does not build them
again; resume builds them from the logs, runs the same loop, and reuses
retained responses.
"""

from collections.abc import Callable
from dataclasses import dataclass, field

from mase.agents.definitions import DecisionStatus, LivePolicyDefinition, TurnOutcome
from mase.agents.diagnostics import step_diagnostics
from mase.agents.requests import (
    REQUEST_LAYOUT,
    CallRecord,
    HistoryTurn,
    StepPart,
    accepted_calls,
    step_part,
    turn_input,
    window,
)
from mase.agents.steps import (
    ModelTransport,
    StepContext,
    StepEnd,
    StepSettings,
    run_step,
)
from mase.checkpoint_types import PolicyCheckpoint, ResumeUnavailable
from mase.encoding import JsonValue
from mase.engine import ActorSession, Engine
from mase.lifecycle import StopReason
from mase.provider import ProviderJournal
from mase.provider_protocol import (
    ParsedResponse,
    ProtocolError,
    ResponseStatus,
    build_request,
    parse_response,
    validate_builtin_policy_identity,
)
from mase.provider_schemas import parse_dispatch_id
from mase.provider_types import InputLimit, ProviderTarget
from mase.schemas import (
    Action,
    DeliveredView,
    ExecutionId,
    ExecutionStatus,
    ParticipantId,
    ParticipantMode,
)
from mase.view.model import View, view_words
from mase.view.primer import instructions as full_instructions
from mase.view.render import render_current, render_history
from mase.view.tools import (
    Read,
    Refusal,
    ToolSet,
    decode_call,
    step_tools,
    tool_set,
)

# Step endings that are limits: the turn keeps its actions and completes when
# an earlier step already answered.
_LIMITS = frozenset({StepEnd.BUDGET, StepEnd.TIME_LIMIT, StepEnd.INPUT_LIMIT})
# Step endings that stop the whole run: a later turn would meet them again.
_STOPS = {
    StepEnd.CONFIGURATION: StopReason.PROVIDER_CONFIGURATION,
    StepEnd.CREDENTIAL_EXPOSURE: StopReason.CREDENTIAL_EXPOSURE,
}


@dataclass(slots=True)
class TurnState:
    """Hold what one turn has done so far.

    The turn loop adds each step, each answered call and each accepted action.
    The fields hold only facts that the decision record or the request keeps.
    """

    steps: list[JsonValue] = field(default_factory=list[JsonValue])
    parts: list[StepPart] = field(default_factory=list[StepPart])
    accepted: list[Action] = field(default_factory=list[Action])
    # Call IDs that earlier steps of this turn answered.
    answered_ids: set[str] = field(default_factory=set[str])
    reads: int = 0
    # Calls that queued an action in earlier steps of this turn.
    queued: int = 0
    # Records that the participant must write in this round, and those that
    # an accepted, checked call writes.
    due: frozenset[str] = frozenset()
    written: set[str] = field(default_factory=set[str])

    @property
    def missing(self) -> frozenset[str]:
        """Return the due records that no accepted call of the turn writes."""
        return self.due - self.written


class LivePolicy:
    """Own one model participant's turn loop.

    The caller owns the engine, journal, transport and their lifetimes.
    """

    def __init__(
        self,
        engine: Engine,
        journal: ProviderJournal,
        definition: LivePolicyDefinition,
        transport: ModelTransport,
        *,
        settings: StepSettings | None = None,
    ) -> None:
        definition = LivePolicyDefinition.model_validate(definition).model_copy(
            deep=True
        )
        account = definition.account
        spec = engine.shared_spec
        participant = spec.participant(account.participant_id)
        if (
            participant.mode is not ParticipantMode.LIVE
            or participant.policy_digest != definition.policy_digest
            or not validate_builtin_policy_identity(
                participant, account.target, controlled_text=False
            )
        ):
            raise ValueError("Live policy differs from its participant declaration.")
        if account.budget.execution_id != spec.execution_id:
            raise ValueError("Live policy belongs to another execution.")
        if account.source == "manual" or account.source != transport.source:
            raise ValueError("Live policy source differs from its transport.")
        if engine.status is ExecutionStatus.READY:
            journal.configure(account)
        elif journal.account(account.participant_id) != account:
            raise ValueError("Live policy account differs from the retained account.")
        self._engine = engine
        self._journal = journal
        self._definition = definition
        self._transport = transport
        self._settings = settings or StepSettings()
        self._spec = spec
        self._action_limit = spec.action_limit(account.participant_id)
        self._end_when_spent = spec.participant(
            account.participant_id
        ).end_turn_when_spent
        self._customs = {item.name: item for item in engine.customs}
        self._tools: ToolSet = tool_set(spec, engine.customs, account.participant_id)
        self._due = spec.due_writes().get(account.participant_id, {})
        self._instructions = full_instructions(spec, definition.instructions)
        self._words = view_words(spec)
        # Earlier turns of the current window, by round; None for no turn.
        self._past: dict[int, HistoryTurn | None] = {}

    @property
    def transport(self) -> ModelTransport:
        return self._transport

    @property
    def execution_id(self) -> ExecutionId:
        return self._definition.account.budget.execution_id

    @property
    def participant_id(self) -> ParticipantId:
        return self._definition.account.participant_id

    @property
    def policy_digest(self) -> str:
        return self._definition.policy_digest

    @property
    def settings(self) -> StepSettings:
        return self._settings

    def checkpoint_state(self) -> PolicyCheckpoint:
        return PolicyCheckpoint(version="derived-turn", state=None)

    def restore_checkpoint(self, checkpoint: PolicyCheckpoint) -> None:
        if checkpoint != self.checkpoint_state():
            raise ResumeUnavailable("Model history checkpoint is incompatible")

    def reset_context(self) -> None:
        """Accept a context reset. History is derived, so nothing is cleared here."""

    # History

    def history(self, round_number: int) -> list[HistoryTurn]:
        """Return the history turns that a request in `round_number` contains.

        A past turn reads the same in every later request, so the policy keeps
        the turns of its window and builds only the rounds that joined it.
        """
        state = self._engine.participant_state(self.participant_id)
        rounds = window(
            round_number, self._spec.memory_rounds, state.first_visible_round
        )
        for past in [item for item in self._past if item not in rounds]:
            del self._past[past]
        turns: list[HistoryTurn] = []
        for past in rounds:
            if past not in self._past:
                self._past[past] = self._history_turn(past)
            turn = self._past[past]
            if turn is not None:
                turns.append(turn)
        return turns

    def _history_turn(self, past: int) -> HistoryTurn | None:
        """Return one earlier turn as later requests show it, or None if empty."""
        delivered = self._engine.history_view(self.participant_id, past)
        if delivered is None:
            return None
        view = View.build(self._spec, delivered, events_only=True)
        parts = self._past_steps(past)
        if view.is_empty and not parts:
            return None
        return HistoryTurn(past, render_history(view), parts)

    def _past_steps(self, past: int) -> tuple[StepPart, ...]:
        decision = self._engine.decision(self.participant_id, past)
        turn = None if decision is None else decision.get("turn")
        if not isinstance(turn, dict):
            return ()
        parts: list[StepPart] = []
        earlier = 0
        target = self._definition.account.target
        for raw in _list(turn.get("steps")):
            if not isinstance(raw, dict) or raw.get("complete") is not True:
                continue
            dispatches = raw.get("dispatches")
            if not isinstance(dispatches, list) or not dispatches:
                raise ValueError("A complete step names no dispatch.")
            record = self._journal.get(parse_dispatch_id(str(dispatches[-1])))
            body = None if record is None else self._journal.response(record)
            if body is None:
                raise ValueError("A complete step has no retained response.")
            calls = [CallRecord.from_json(item) for item in _list(raw.get("calls"))]
            parts.append(
                step_part(
                    parse_response(body, target).kept,
                    calls,
                    self._engine.version_value,
                    round_number=past,
                    earlier_accepted=earlier,
                    words=self._words,
                )
            )
            earlier += accepted_calls(calls)
        return tuple(parts)

    # Turn

    async def run_turn(
        self,
        session: ActorSession,
        delivered: DeliveredView,
        *,
        deadline: float,
        turn_deadline: float,
    ) -> TurnOutcome:
        """Run the steps of one turn and return its outcome."""
        spec = self._spec
        target = self._definition.account.target
        view = View.build(spec, delivered)
        history = self.history(delivered.round)
        current = render_current(view)
        context = StepContext(
            self._journal,
            self._transport,
            self._definition.account,
            self.participant_id,
            delivered.view_id,
            delivered.round,
        )
        turn = TurnState(due=self._due.get(delivered.round, frozenset()))
        resends = {
            "empty": self._settings.empty_response_retries,
            "answer": self._settings.answer_retries,
        }
        for step in range(spec.limits.max_steps_per_turn):
            tools = step_tools(
                spec, self._tools, view, spent=turn.queued >= self._action_limit
            )
            request = build_request(
                target,
                self._instructions,
                tools.json,
                turn_input(history, current, turn.parts),
            )
            try:
                if len(request) > target.max_request_bytes:
                    raise InputLimit("Request exceeds the target byte limit.")
                outcome = await run_step(
                    context,
                    self._settings,
                    step,
                    request,
                    deadline=deadline,
                    turn_deadline=turn_deadline,
                    unusable=_unusable(
                        target,
                        first=step == 0 and tools.acts,
                        missing=bool(turn.missing) and turn.queued < self._action_limit,
                    ),
                    resends=resends,
                )
            except InputLimit:
                return self._ended(StepEnd.INPUT_LIMIT, step, turn)
            record: dict[str, JsonValue] = {
                "step": step,
                "dispatches": [str(item) for item in outcome.dispatches],
                "complete": False,
                "diagnostics": step_diagnostics(
                    self._journal,
                    outcome.dispatches,
                    lambda body: parse_response(body, target),
                ),
            }
            turn.steps.append(record)
            if outcome.end is not StepEnd.RESPONSE or outcome.body is None:
                return self._ended(outcome.end, step, turn)
            try:
                parsed = parse_response(outcome.body, target)
            except ProtocolError:
                return self._finish("failed", "invalid_response", turn)
            calls = self._calls(session, view, tools, parsed, turn)
            record["complete"] = True
            record["calls"] = [call.to_json() for call in calls]
            turn.parts.append(
                step_part(
                    parsed.kept,
                    calls,
                    self._engine.version_value,
                    round_number=delivered.round,
                    earlier_accepted=turn.queued,
                    words=self._words,
                )
            )
            turn.queued += accepted_calls(calls)
            if parsed.status is ResponseStatus.INCOMPLETE:
                return self._finish("completed", None, turn, ended="output_limit")
            if not continues(parsed):
                # A first response without a call or text, while the model can
                # act, says nothing: it can be a wait or a failure, unlike a reply.
                empty = step == 0 and tools.acts and silent(parsed)
                ended = "no_output" if empty else "no_calls"
                return self._finish("completed", None, turn, ended=ended)
            if self._end_when_spent and turn.queued >= self._action_limit:
                # The answers of this step reach the model with its history.
                return self._finish("completed", None, turn, ended="allowance")
        return self._finish("completed", None, turn, ended="step_limit")

    def _calls(
        self,
        session: ActorSession,
        view: View,
        tools: ToolSet,
        parsed: ParsedResponse,
        turn: TurnState,
    ) -> list[CallRecord]:
        """Answer the calls of one response and record them in `turn`.

        Each record names the MASE name of a built-in tool that the model
        called by its shown name.
        """
        records: list[CallRecord] = []
        limit_reads = self._spec.limits.max_reads_per_turn
        for call in parsed.calls:
            code = self._words.tool_code(call.name)
            if not call.finished:
                records.append(CallRecord(call.call_id, code, "unfinished"))
                continue
            # The action ID derives from the call ID. A repeated call ID in a
            # later step would name the same action with other content.
            if call.call_id in turn.answered_ids:
                records.append(
                    CallRecord(call.call_id, code, "refused", "duplicate_call")
                )
                continue
            turn.answered_ids.add(call.call_id)
            decoded = decode_call(
                spec=self._spec,
                customs=self._customs,
                tools=tools,
                names=view.names,
                participant=self.participant_id,
                round_number=view.round,
                call_id=call.call_id,
                tool=call.name,
                arguments_text=call.arguments,
            )
            if isinstance(decoded, Refusal):
                records.append(
                    CallRecord(
                        call.call_id,
                        decoded.tool,
                        "refused",
                        decoded.reason,
                        detail=decoded.detail,
                    )
                )
            elif isinstance(decoded, Read):
                if turn.reads >= limit_reads:
                    records.append(
                        CallRecord(call.call_id, code, "refused", "read_limit")
                    )
                    continue
                answer = self._engine.read(session, decoded.resource_id)
                turn.reads += 1
                version = answer.get("version")
                if answer.get("status") != "ok" or type(version) is not int:
                    records.append(
                        CallRecord(call.call_id, code, "refused", "no_permission")
                    )
                    continue
                kind = view.names.kind(decoded.resource_id)
                records.append(
                    CallRecord(
                        call.call_id,
                        code,
                        "read",
                        resource_id=decoded.resource_id,
                        version=version,
                        name=view.names.resource(decoded.resource_id),
                        kind=None if kind is None else kind.value,
                    )
                )
            else:
                refusal = (
                    self._engine.check_call(session, view, decoded.action)
                    if self._spec.view.check_calls
                    else None
                )
                if refusal is not None:
                    # A refused call becomes no action and uses no allowance.
                    records.append(
                        CallRecord(
                            call.call_id,
                            code,
                            "refused",
                            refusal.reason,
                            detail=refusal.detail,
                        )
                    )
                    continue
                if len(turn.accepted) >= self._action_limit:
                    records.append(
                        CallRecord(call.call_id, code, "refused", "action_limit")
                    )
                    continue
                turn.accepted.append(decoded.action)
                if decoded.action.target in turn.due:
                    turn.written.add(decoded.action.target)
                records.append(
                    CallRecord(
                        call.call_id,
                        code,
                        "accepted",
                        action_id=str(decoded.action.action_id),
                    )
                )
        return records

    def _ended(self, end: StepEnd, step: int, turn: TurnState) -> TurnOutcome:
        if end in _LIMITS and step > 0:
            return self._finish("completed", None, turn, ended=end.value)
        if end in {StepEnd.UNKNOWN, StepEnd.UNKNOWN_AT_RESUME}:
            return self._finish("unknown", end.value, turn)
        stop = _STOPS.get(end)
        return self._finish("failed", end.value, turn, stop=stop)

    def _finish(
        self,
        status: DecisionStatus,
        reason: str | None,
        turn: TurnState,
        *,
        ended: str | None = None,
        stop: StopReason | None = None,
    ) -> TurnOutcome:
        record: dict[str, JsonValue] = {
            "layout": REQUEST_LAYOUT,
            "steps": turn.steps,
            "ended": ended or reason or "no_calls",
        }
        return TurnOutcome(status, reason, tuple(turn.accepted), {"turn": record}, stop)


def silent(parsed: ParsedResponse) -> bool:
    """Return whether a response holds neither a tool call nor text."""
    return not parsed.calls and not parsed.text.strip()


def _unusable(
    target: ProviderTarget, *, first: bool, missing: bool
) -> Callable[[bytes], tuple[str, ...]]:
    """Return the faults that make a response unusable for this step.

    `"empty"`: the first response holds neither a call nor text while the
    model can act. `"answer"`: the response would end the turn while a due
    record has no accepted write and the allowance still permits one
    (`missing`). An invalid response has no fault here: the turn reports it,
    and another attempt would hide it.
    """

    def check(body: bytes) -> tuple[str, ...]:
        try:
            parsed = parse_response(body, target)
        except ProtocolError:
            return ()
        kinds: list[str] = []
        if first and silent(parsed):
            kinds.append("empty")
        if missing and not continues(parsed):
            kinds.append("answer")
        return tuple(kinds)

    return check


def continues(parsed: ParsedResponse) -> bool:
    """Return whether the turn takes another step after this complete response.

    Each function call gets its output in the next step, as tool-using models
    expect. A reply without a function call ends the turn. The step limit
    bounds the loop.
    """
    return any(call.finished for call in parsed.calls)


def _list(value: JsonValue) -> list[JsonValue]:
    return value if isinstance(value, list) else []
