"""Let trusted code choose actions and a model write only the message text.

A controller is project code. For each view it returns a `RenderPlan`: the
exact actions of the turn, and for each `send_message` action a description
of the text to write (intent, allowed facts, forbidden claims, required
facts). The model writes the texts in one step, with no tools and no history.
The platform replaces only the `text` argument of the selected actions.
A response without a valid answer is sent again, like a failed request,
within `answer_retries`.

The world log keeps the plan in a `decision.planned` event before the
request, so resume and the verifier read it back instead of calling the
controller again.
"""

from collections.abc import Callable
from typing import cast

from mase.agents.controlled_protocol import (
    RenderMessage as RenderMessage,
)
from mase.agents.controlled_protocol import (
    RenderPlan,
    TextCheck,
    apply_texts,
    build_request,
)
from mase.agents.definitions import ControlledTextPolicyDefinition, TurnOutcome
from mase.agents.diagnostics import step_diagnostics
from mase.agents.steps import (
    ModelTransport,
    StepContext,
    StepEnd,
    StepSettings,
    run_step,
)
from mase.checkpoint_types import (
    Checkpointable,
    PolicyCheckpoint,
    ResumeUnavailable,
    callback_state,
)
from mase.encoding import JsonValue, canonical_bytes
from mase.engine import ActorSession, Engine
from mase.lifecycle import StopReason
from mase.provider import ProviderJournal
from mase.provider_protocol import (
    ProtocolError,
    parse_response,
    validate_builtin_policy_identity,
)
from mase.provider_types import ProviderTarget
from mase.schemas import (
    DeliveredView,
    ExecutionId,
    ExecutionStatus,
    ParticipantId,
    ParticipantMode,
)
from mase.view.model import View

type Controller = Callable[[View], RenderPlan]


class ControlledTextPolicy:
    """Run the one-step writing turn of a controlled participant."""

    def __init__(
        self,
        engine: Engine,
        journal: ProviderJournal,
        definition: ControlledTextPolicyDefinition,
        controller: Controller,
        transport: ModelTransport,
        *,
        settings: StepSettings | None = None,
    ) -> None:
        account = definition.account
        spec = engine.shared_spec
        participant = spec.participant(account.participant_id)
        if (
            participant.mode is not ParticipantMode.CONTROLLED
            or participant.policy_digest != definition.policy_digest
            or not validate_builtin_policy_identity(
                participant, account.target, controlled_text=True
            )
        ):
            raise ValueError("Controlled policy differs from its participant.")
        if account.source == "manual" or account.source != transport.source:
            raise ValueError("Controlled policy source differs from its transport.")
        if engine.status is ExecutionStatus.READY:
            journal.configure(account)
        elif journal.account(account.participant_id) != account:
            raise ValueError("Controlled policy account differs from the retained one.")
        self._engine = engine
        self._spec = spec
        self._journal = journal
        self._definition = definition
        self._controller = controller
        # The controller can test each written text; its digest names the code.
        check: object = getattr(controller, "check_text", None)
        self._check = cast(TextCheck, check) if callable(check) else None
        self._transport = transport
        self._settings = settings or StepSettings()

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
        state = callback_state(self._controller, required=True)
        assert state is not None
        return state

    def restore_checkpoint(self, checkpoint: PolicyCheckpoint) -> None:
        if not isinstance(self._controller, Checkpointable):
            raise ResumeUnavailable("Controller must declare checkpoint support")
        self._controller.restore_checkpoint(checkpoint)

    def reset_context(self) -> None:
        reset = getattr(self._controller, "reset_context", None)
        if callable(reset):
            reset()

    async def run_turn(
        self,
        session: ActorSession,
        delivered: DeliveredView,
        *,
        deadline: float,
        turn_deadline: float,
    ) -> TurnOutcome:
        spec = self._spec
        target = self._definition.account.target
        view = View.build(spec, delivered)
        # A resumed turn uses the plan that its first run logged.
        logged = self._engine.plan(self.participant_id, delivered.round)
        if logged is not None:
            plan = RenderPlan.model_validate_json(canonical_bytes(logged)).checked()
        else:
            plan = RenderPlan.model_validate(
                self._controller(view).model_dump()
            ).checked()
            for action in plan.actions:
                if action.participant_id != self.participant_id or (
                    action.execution_id != spec.execution_id
                ):
                    raise ValueError("A planned action has another identity")
            self._engine.record_plan(
                session,
                delivered.view_id,
                plan.model_dump(mode="json"),
                self._definition.controller_digest,
            )
        if not plan.messages:
            return TurnOutcome("completed", None, plan.actions, {})
        detail: dict[str, JsonValue] = {}
        request = build_request(target, self._definition, plan, view)
        outcome = await run_step(
            StepContext(
                self._journal,
                self._transport,
                self._definition.account,
                self.participant_id,
                delivered.view_id,
                delivered.round,
            ),
            self._settings,
            0,
            request,
            deadline=deadline,
            turn_deadline=turn_deadline,
            # The plan fixes the actions, so a missing answer is always a
            # fault, never a choice.
            unusable=lambda body: (
                () if _answers(plan, body, target, self._check) else ("answer",)
            ),
            resends={"answer": self._settings.answer_retries},
        )
        step: dict[str, JsonValue] = {
            "step": 0,
            "dispatches": [str(item) for item in outcome.dispatches],
            "complete": outcome.end is StepEnd.RESPONSE,
            "diagnostics": step_diagnostics(
                self._journal,
                outcome.dispatches,
                lambda body: apply_texts(plan, body, target, self._check),
            ),
        }
        detail["turn"] = {"steps": [step], "ended": outcome.end.value}
        if outcome.end is not StepEnd.RESPONSE or outcome.body is None:
            status = (
                "unknown"
                if outcome.end in {StepEnd.UNKNOWN, StepEnd.UNKNOWN_AT_RESUME}
                else "failed"
            )
            stop = {
                StepEnd.CONFIGURATION: StopReason.PROVIDER_CONFIGURATION,
                StepEnd.CREDENTIAL_EXPOSURE: StopReason.CREDENTIAL_EXPOSURE,
            }.get(outcome.end)
            return TurnOutcome(status, outcome.end.value, (), detail, stop)
        try:
            actions = apply_texts(plan, outcome.body, target, self._check)
        except (ProtocolError, ValueError):
            ended = _unusable_ending(outcome.body, target)
            detail["turn"] = {"steps": [step], "ended": ended}
            return TurnOutcome("failed", ended, (), detail)
        return TurnOutcome("completed", None, actions, detail)


def _unusable_ending(body: bytes, target: ProviderTarget) -> str:
    """Name why a final response gave no answer.

    A response that breaks the Responses schema is `invalid_response`. A
    response that parses but holds no usable texts is `unusable_answer`.
    """
    try:
        parse_response(body, target)
    except ProtocolError:
        return "invalid_response"
    return "unusable_answer"


def _answers(
    plan: RenderPlan, body: bytes, target: ProviderTarget, check: TextCheck | None
) -> bool:
    """Return whether a response holds a valid text for every planned message."""
    try:
        apply_texts(plan, body, target, check)
    except (ProtocolError, ValueError):
        return False
    return True
