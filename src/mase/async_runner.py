"""Run scripted and model participants round by round.

Each round delivers every view, then collects all turns concurrently. A model
turn never raises for model or provider faults: it returns a typed outcome,
and its decision is saved as soon as the turn ends. A fault in platform code
closes provider admission; the other turns finish their sent requests (drain)
instead of being cancelled, so no request becomes unknown because of another
participant. The world applies the round's actions after every turn ends.

The same loop resumes a run. It skips turns whose decisions ended, reruns
started turns (which reuse retained responses), and skips actions that
already have results.
"""

import asyncio
import shutil
from collections.abc import Callable, Generator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Literal, Protocol, cast, runtime_checkable

from mase.agents.endings import TurnEnd, counted_failures, round_stop
from mase.agents.live import TurnOutcome
from mase.agents.pacing import RateController, shared_pacer
from mase.agents.steps import BudgetQueue, StepSettings
from mase.authoring import ParticipantPolicy, validate_action_batch
from mase.checkpoint_types import PolicyCheckpoint, UncertainDispatch, callback_state
from mase.completion import CompletionPolicy
from mase.encoding import canonical_bytes
from mase.engine import ActorSession, AdmissionClosed, Engine
from mase.execution_errors import PolicyFailure
from mase.lifecycle import StopReason
from mase.provider import ProviderJournal
from mase.provider_errors import ProviderAccountUnavailable
from mase.provider_types import DispatchState
from mase.run_settings import RunSettings as RunSettings
from mase.runner import (
    ActionBatch,
    CompletionPolicyFailure,
    CompletionStopped,
    WallLimitExceeded,
    check_completion_policy,
    evaluate_completion,
    execute_ordered_actions,
    reset_targets,
)
from mase.schemas import (
    Action,
    DeliveredView,
    ExecutionId,
    ExecutionSpec,
    ExecutionStatus,
    ParticipantId,
    ParticipantMode,
)
from mase.storage import EvidenceCapacityExhausted
from mase.view.model import View

MODEL_MODES = frozenset({ParticipantMode.LIVE, ParticipantMode.CONTROLLED})


@runtime_checkable
class ModelPolicy(Protocol):
    """Run one model participant's turn and return its outcome."""

    @property
    def execution_id(self) -> ExecutionId: ...

    @property
    def participant_id(self) -> ParticipantId: ...

    @property
    def policy_digest(self) -> str: ...

    @property
    def settings(self) -> StepSettings: ...

    @property
    def transport(self) -> object:
        """Return the provider transport; policies that share one share a pacer."""
        ...

    def reset_context(self) -> None: ...

    async def run_turn(
        self,
        session: ActorSession,
        delivered: DeliveredView,
        *,
        deadline: float,
        turn_deadline: float,
    ) -> TurnOutcome: ...


type MixedPolicy = ParticipantPolicy | ModelPolicy


@runtime_checkable
class Resettable(Protocol):
    def reset_context(self) -> None: ...


def check_policies(
    spec: ExecutionSpec, policies: Mapping[ParticipantId, MixedPolicy]
) -> None:
    """Require one policy for each participant, with the declared kind and digest."""
    expected = {participant.participant_id for participant in spec.participants}
    if set(policies) != expected:
        raise ValueError("Policies must match the execution participants exactly")
    targets = reset_targets(spec)
    for participant in spec.participants:
        policy = policies[participant.participant_id]
        if participant.mode in MODEL_MODES:
            if not isinstance(policy, ModelPolicy):
                raise ValueError("A model participant requires a model policy")
            if (
                policy.participant_id != participant.participant_id
                or policy.execution_id != spec.execution_id
            ):
                raise ValueError(
                    "Model policy identity differs from its scheduled participant"
                )
        elif not callable(getattr(policy, "decide", None)):
            raise ValueError("A scripted participant requires a decide method")
        if participant.participant_id in targets and not callable(
            getattr(policy, "reset_context", None)
        ):
            raise ValueError("A declared context reset requires a resettable policy")
        if participant.policy_digest is not None:
            if getattr(policy, "policy_digest", None) != participant.policy_digest:
                raise ValueError(
                    "Policy digest differs from the execution specification"
                )


@dataclass(slots=True)
class _Round:
    """Collect the platform faults and run stops that the round's turns report.

    Stop rules that count failed turns read the decision records instead, so
    a resumed round also counts the turns of an earlier process.
    """

    faults: list[BaseException]
    stops: list[StopReason]
    retain_policy_state: bool = False
    unpaid: ProviderAccountUnavailable | None = None


def _decision_kind(
    engine: Engine, participant: ParticipantId, round_number: int
) -> str | None:
    record = engine.decision(participant, round_number)
    return None if record is None else str(record["kind"])


def _save(
    engine: Engine,
    session: ActorSession,
    delivered: DeliveredView,
    outcome: TurnOutcome,
    checkpoint: PolicyCheckpoint | None = None,
) -> None:
    if outcome.status == "completed":
        engine.complete_decision(
            session,
            delivered.view_id,
            outcome.actions,
            detail=outcome.detail,
            checkpoint_state=checkpoint,
        )
        return
    engine.fail_decision(
        session,
        delivered.view_id,
        status=outcome.status,
        reason=outcome.reason or outcome.status,
        actions=outcome.actions,
        detail=outcome.detail,
        checkpoint_state=checkpoint,
    )


async def _model_turn(
    engine: Engine,
    journal: ProviderJournal | None,
    policy: ModelPolicy,
    session: ActorSession,
    delivered: DeliveredView,
    state: _Round,
    *,
    deadline: float,
    turn_deadline: float,
) -> None:
    try:
        outcome = await policy.run_turn(
            session, delivered, deadline=deadline, turn_deadline=turn_deadline
        )
        _save(
            engine,
            session,
            delivered,
            outcome,
            callback_state(policy, required=True)
            if state.retain_policy_state
            else None,
        )
    except ProviderAccountUnavailable as exc:
        # The decision stays open until the caller can fund the next request.
        state.unpaid = exc
        return
    except Exception as fault:
        if (
            isinstance(fault, AdmissionClosed)
            and engine.status is not ExecutionStatus.RUNNING
        ):
            return
        # Platform fault: close admission so that the other turns drain.
        state.faults.append(fault)
        if journal is not None:
            try:
                journal.close_admission()
            except Exception as cleanup:
                fault.add_note(f"Closing admission failed: {cleanup!r}")
        return
    if outcome.stop is not None:
        state.stops.append(outcome.stop)
        if journal is not None:
            journal.close_admission()


@dataclass(frozen=True, slots=True)
class RunPlan:
    """Hold what the rounds read from the fixed spec, computed once per run."""

    spec: ExecutionSpec
    models: tuple[ParticipantId, ...]
    failure_threshold: int
    action_limits: dict[ParticipantId, int]

    @classmethod
    def of(cls, engine: Engine) -> "RunPlan":
        spec = engine.shared_spec
        return cls(
            spec,
            tuple(
                item.participant_id
                for item in spec.participants
                if item.mode in MODEL_MODES
            ),
            spec.failure_threshold,
            spec.action_limits(),
        )


@contextmanager
def timed(timings: dict[str, float] | None, stage: str) -> Generator[None]:
    """Add the seconds that the block takes to one stage of `timings`."""
    started = monotonic()
    try:
        yield
    finally:
        if timings is not None:
            timings[stage] = timings.get(stage, 0.0) + monotonic() - started


async def run_round_async(
    engine: Engine,
    policies: Mapping[ParticipantId, MixedPolicy],
    *,
    journal: ProviderJournal | None,
    deadline: float,
    settings: RunSettings,
    clock: Callable[[], float] = monotonic,
    retain_policy_state: bool = False,
    plan: RunPlan | None = None,
    timings: dict[str, float] | None = None,
) -> StopReason | None:
    """Run one round. Return a stop reason when the run must stop after it."""
    plan = plan or RunPlan.of(engine)
    spec = plan.spec
    round_number = engine.round
    for participant_id, reset in engine.pending_context_resets():
        policy = policies[participant_id]
        if not isinstance(policy, Resettable):
            raise ValueError("A context reset requires a resettable policy")
        policy.reset_context()
        # Save the cleared state with the acknowledgement. Otherwise a crash
        # before the next decision restores the state from before the reset.
        engine.acknowledge_context_reset(
            participant_id, reset, checkpoint_state=callback_state(policy)
        )
    active = set(engine.active_participants)
    state = _Round([], [], retain_policy_state=retain_policy_state)
    batches: dict[ParticipantId, ActionBatch] = {}
    pending: list[tuple[ModelPolicy, ActorSession, DeliveredView]] = []
    sessions: dict[ParticipantId, ActorSession] = {}
    for participant in spec.participants:
        participant_id = participant.participant_id
        if participant_id not in active:
            continue
        if clock() >= deadline:
            raise WallLimitExceeded("Execution reached its local wall limit")
        with timed(timings, "delivery"):
            session = engine.bind(participant_id)
            sessions[participant_id] = session
            delivered = engine.deliver(session)
            kind = _decision_kind(engine, participant_id, round_number)
            if kind is None:
                engine.begin_decision(session, delivered.view_id)
        if kind is not None and kind != "decision.started":
            continue
        policy = policies[participant_id]
        if participant.mode in MODEL_MODES:
            assert isinstance(policy, ModelPolicy)
            pending.append((policy, session, delivered))
            continue
        with timed(timings, "decisions"):
            try:
                scripted = cast(ParticipantPolicy, policy)
                batch = scripted.decide(View.build(spec, delivered))
                actions = validate_action_batch(
                    batch, spec, participant_id, plan.action_limits[participant_id]
                )
            except Exception as exc:
                raise PolicyFailure(
                    f"Policy failed for participant {participant_id}",
                    execution_id=spec.execution_id,
                    participant_id=participant_id,
                ) from exc
            engine.complete_decision(
                session,
                delivered.view_id,
                actions,
                checkpoint_state=callback_state(policy),
            )
    turn_deadline = min(deadline, clock() + settings.turn_timeout_seconds)
    with timed(timings, "decisions"):
        async with asyncio.TaskGroup() as group:
            for policy, session, delivered in pending:
                group.create_task(
                    _model_turn(
                        engine,
                        journal,
                        policy,
                        session,
                        delivered,
                        state,
                        deadline=deadline,
                        turn_deadline=turn_deadline,
                    )
                )
    if state.faults:
        raise PolicyFailure(
            "A model turn failed in platform code",
            execution_id=spec.execution_id,
        ) from state.faults[0]
    if state.unpaid is not None and engine.status is ExecutionStatus.RUNNING:
        raise state.unpaid
    if engine.status is not ExecutionStatus.RUNNING:
        return None
    for participant_id in active:
        record = engine.decision(participant_id, round_number)
        if record is None:
            continue
        actions = record.get("actions")
        if isinstance(actions, list) and actions:
            batches[participant_id] = ActionBatch(
                participant_id,
                sessions[participant_id],
                tuple(
                    Action.model_validate_json(canonical_bytes(item))
                    for item in actions
                ),
            )
    with timed(timings, "commit"):
        execute_ordered_actions(
            engine,
            batches,
            execution_id=spec.execution_id,
            deadline=deadline,
            clock=clock,
        )
    if state.stops:
        return state.stops[0]
    return _turn_stop(engine, journal, round_number, plan)


def _model_ends(engine: Engine, round_number: int, plan: RunPlan) -> list[TurnEnd]:
    ends: list[TurnEnd] = []
    for participant in plan.models:
        record = engine.decision(participant, round_number)
        if record is None or record["kind"] == "decision.started":
            continue
        reason = record.get("reason")
        ends.append(
            TurnEnd(
                str(record["kind"]).removeprefix("decision."),
                reason if isinstance(reason, str) else None,
            )
        )
    return ends


def _turn_stop(
    engine: Engine,
    journal: ProviderJournal | None,
    round_number: int,
    plan: RunPlan,
) -> StopReason | None:
    """Apply the stop rules for model turns after the round's actions."""
    if journal is not None and journal.overrun():
        return StopReason.USAGE_OVERRUN
    current = _model_ends(engine, round_number, plan)
    previous = _model_ends(engine, round_number - 1, plan) if round_number else []
    stop = round_stop(current, previous)
    if stop is not None:
        return stop
    if any(end.status != "completed" for end in current) and (
        counted_failures(engine.failure_reasons()) > plan.failure_threshold
    ):
        return StopReason.FAILED_DECISIONS
    return None


# Before each round, the file system must hold room for the round and for the
# export at the end. A round needs twice the largest growth of an earlier
# round, at least the floor. The export writes the logs, the tables, and the
# transcripts beside the working store, about twice the retained evidence.
ROUND_RESERVE_FLOOR_BYTES = 64 * 1024 * 1024
EXPORT_RESERVE_FACTOR = 2


def free_disk_bytes(directory: Path) -> int:
    """Return the free bytes of the file system that holds `directory`."""
    return shutil.disk_usage(directory).free


@dataclass(slots=True)
class _DiskGuard:
    """Decide before each round whether the disk can hold it and the export."""

    directory: Path
    retained: int
    largest: int = 0

    def room(self, retained: int) -> bool:
        self.largest = max(self.largest, retained - self.retained)
        self.retained = retained
        needed = (
            max(2 * self.largest, ROUND_RESERVE_FLOOR_BYTES)
            + EXPORT_RESERVE_FACTOR * retained
        )
        return free_disk_bytes(self.directory) >= needed


def _storage_exhausted(failure: BaseException) -> bool:
    """Return whether a failure, or one of its causes, is full evidence storage."""
    seen: set[int] = set()
    current: BaseException | None = failure
    while current is not None and id(current) not in seen:
        if isinstance(current, EvidenceCapacityExhausted):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def _stop_reason(failure: BaseException) -> StopReason:
    if isinstance(failure, WallLimitExceeded):
        return StopReason.WALL_LIMIT
    if isinstance(failure, PolicyFailure):
        return StopReason.POLICY_FAILURE
    if isinstance(failure, CompletionPolicyFailure):
        return StopReason.COMPLETION_POLICY_FAILURE
    if isinstance(failure, (asyncio.CancelledError, KeyboardInterrupt)):
        return StopReason.INTERRUPTED
    if isinstance(failure, ProviderAccountUnavailable):
        return StopReason.PROVIDER_ACCOUNT
    return StopReason.EXECUTION_FAILURE


async def run_async(
    engine: Engine,
    policies: Mapping[ParticipantId, MixedPolicy],
    *,
    journal: ProviderJournal | None = None,
    rounds: int | None = None,
    completion: CompletionPolicy | None = None,
    settings: RunSettings | None = None,
    pause_after_round: int | None = None,
    clock: Callable[[], float] = monotonic,
    deadline: float | None = None,
    progress: Callable[[Literal["round", "advance", "finish"], str | None], None]
    | None = None,
    preserve_interruption: bool = False,
    pause_requested: Callable[[], bool] | None = None,
    timings: dict[str, float] | None = None,
) -> str | None:
    """Run or continue an execution. Return the world digest after freezing.

    `rounds` bounds the rounds that this call runs; None runs to the horizon.
    With `pause_after_round`, the call returns None after that round's actions
    and leaves the execution running, so another process can resume it.
    """
    plan = RunPlan.of(engine)
    spec = plan.spec
    settings = settings or RunSettings()
    with ExitStack() as stack:
        # One pacer per transport: policies that share a provider connection
        # share its concurrency and its rate limits, also with other runs of
        # this process that use the transport now.
        pacers: dict[int, RateController] = {}
        # One queue per run: every model policy waits on the same shared budgets.
        budgets = BudgetQueue()
        for policy in policies.values():
            if isinstance(policy, ModelPolicy):
                pacer = pacers.get(id(policy.transport))
                if pacer is None:
                    assigned = policy.settings.pacer
                    pacer = pacers[id(policy.transport)] = (
                        assigned
                        if assigned.attached
                        else stack.enter_context(
                            shared_pacer(
                                policy.transport,
                                settings.max_concurrent_requests,
                                settings.rate_limit,
                            )
                        )
                    )
                policy.settings.pacer = pacer
                policy.settings.budgets = budgets
                policy.settings.clock = clock
                policy.settings.provider_retries = settings.provider_retries
                policy.settings.empty_response_retries = settings.empty_response_retries
                policy.settings.answer_retries = settings.answer_limit
                policy.settings.unknown_retries = settings.unknown_retries
        check_policies(spec, policies)
        check_completion_policy(spec, completion)
        engine.configure_run(settings)
        if engine.status not in {ExecutionStatus.READY, ExecutionStatus.RUNNING}:
            raise ValueError("Execution must be ready or running")
        deadline = (
            clock() + spec.limits.wall_limit_seconds if deadline is None else deadline
        )
        try:
            if engine.status is ExecutionStatus.READY:
                engine.start()
            remaining = spec.rounds - engine.round if rounds is None else rounds
            disk = _DiskGuard(engine.directory, engine.retained_evidence_bytes())
            for index in range(remaining):
                if not disk.room(engine.retained_evidence_bytes()):
                    if progress is not None:
                        progress("finish", StopReason.STORAGE_EXHAUSTED)
                    engine.stop(StopReason.STORAGE_EXHAUSTED)
                    return engine.freeze()
                stop = await run_round_async(
                    engine,
                    policies,
                    journal=journal,
                    deadline=deadline,
                    settings=settings,
                    clock=clock,
                    retain_policy_state=progress is not None,
                    plan=plan,
                    timings=timings,
                )
                if engine.status is not ExecutionStatus.RUNNING:
                    return engine.freeze()
                if stop is not None:
                    if progress is not None:
                        progress("finish", stop)
                    engine.stop(stop)
                    return engine.freeze()
                if clock() >= deadline:
                    raise WallLimitExceeded("Execution reached its local wall limit")
                if completion is not None:
                    try:
                        reason = evaluate_completion(engine, completion)
                    except CompletionStopped:
                        return engine.freeze()
                    if clock() >= deadline:
                        raise WallLimitExceeded(
                            "Execution reached its local wall limit"
                        )
                    if reason is not None:
                        if progress is not None:
                            progress("finish", reason.value)
                        engine.stop(reason.value)
                        return engine.freeze()
                last = index + 1 == remaining or engine.round + 1 >= spec.rounds
                if progress is not None:
                    progress(
                        "finish" if last else "advance",
                        StopReason.HORIZON_EXHAUSTED
                        if last and completion is not None
                        else StopReason.COMPLETED
                        if last
                        else None,
                    )
                if not last and (
                    (
                        pause_after_round is not None
                        and engine.round == pause_after_round
                    )
                    or (pause_requested is not None and pause_requested())
                ):
                    engine.advance_round()
                    return None
                if last:
                    break
                if clock() >= deadline:
                    raise WallLimitExceeded("Execution reached its local wall limit")
                engine.advance_round()
            if engine.status is ExecutionStatus.RUNNING:
                engine.stop(
                    StopReason.HORIZON_EXHAUSTED
                    if completion is not None
                    else StopReason.COMPLETED
                )
            return engine.freeze()
        except (Exception, asyncio.CancelledError, KeyboardInterrupt) as failure:
            if isinstance(failure, AdmissionClosed) and engine.status in {
                ExecutionStatus.DRAINING,
                ExecutionStatus.FROZEN,
            }:
                return engine.freeze()
            if preserve_interruption and isinstance(
                failure,
                (asyncio.CancelledError, KeyboardInterrupt, ProviderAccountUnavailable),
            ):
                raise
            # A full evidence log is a declared limit: the run stops and closes
            # inside the reserve that each log keeps for its last events.
            if _storage_exhausted(failure) and engine.status in {
                ExecutionStatus.RUNNING,
                ExecutionStatus.DRAINING,
            }:
                engine.stop(StopReason.STORAGE_EXHAUSTED)
                return engine.freeze()
            try:
                engine.stop(_stop_reason(failure))
            except Exception as cleanup:
                failure.add_note(
                    f"Stop failed with {type(cleanup).__name__}: {cleanup}"
                )
            raise


async def resume_async(
    engine: Engine,
    journal: ProviderJournal,
    policies: Mapping[ParticipantId, MixedPolicy],
    *,
    rounds: int | None = None,
    completion: CompletionPolicy | None = None,
    settings: RunSettings | None = None,
    pause_after_round: int | None = None,
    unknown_on_resume: Literal["block", "skip"] = "block",
    clock: Callable[[], float] = monotonic,
    deadline: float | None = None,
    progress: Callable[[Literal["round", "advance", "finish"], str | None], None]
    | None = None,
    preserve_interruption: bool = False,
    pause_requested: Callable[[], bool] | None = None,
    timings: dict[str, float] | None = None,
) -> str | None:
    """Close requests that a crash left open, then continue the run.

    A sent request without a response becomes unknown and keeps its
    reservation. When a turn that has not ended holds such a request,
    `unknown_on_resume` decides: `block` raises `UncertainDispatch` and
    changes nothing else; `skip` ends that turn as unknown, sends nothing
    again, and continues. The choice is logged.
    """
    journal.recover()
    round_number = engine.round
    for participant in engine.active_participants:
        record = engine.decision(participant, round_number)
        if record is None or record["kind"] != "decision.started":
            continue
        for step in range(engine.shared_spec.limits.max_steps_per_turn):
            attempts = journal.attempts(participant, round_number, step)
            # An unknown request that a later attempt followed was retried in
            # its turn (`unknown_retries`); only the last attempt can block.
            last = attempts[-1] if attempts else None
            if (
                last is not None
                and last.state is DispatchState.UNKNOWN
                and unknown_on_resume == "block"
            ):
                raise UncertainDispatch(
                    f"Provider response is unknown for dispatch {last.dispatch_id}"
                )
    engine.record_resume({"unknown_on_resume": unknown_on_resume})
    return await run_async(
        engine,
        policies,
        journal=journal,
        rounds=rounds,
        completion=completion,
        settings=settings,
        pause_after_round=pause_after_round,
        clock=clock,
        deadline=deadline,
        progress=progress,
        preserve_interruption=preserve_interruption,
        pause_requested=pause_requested,
        timings=timings,
    )


def run(
    engine: Engine,
    policies: Mapping[ParticipantId, ParticipantPolicy],
    *,
    rounds: int,
    completion: CompletionPolicy | None = None,
    clock: Callable[[], float] = monotonic,
) -> str:
    """Run scripted participants through the common asynchronous scheduler."""
    if type(rounds) is not int or not 1 <= rounds <= engine.spec.rounds - engine.round:
        raise ValueError("Requested rounds exceed the execution limit")
    result = asyncio.run(
        run_async(engine, policies, rounds=rounds, completion=completion, clock=clock)
    )
    if result is None:
        raise RuntimeError("A synchronous run ended without frozen evidence")
    return result
