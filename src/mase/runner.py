"""Apply ordered action batches, evaluate completion, and name run limits."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from mase.completion import CompletionPolicy, CompletionReason
from mase.engine import ActorSession, AdmissionClosed, Engine
from mase.execution_errors import ActionFailure
from mase.execution_errors import PolicyFailure as PolicyFailure
from mase.schemas import (
    Action,
    ContextReset,
    DispatchId,
    ExecutionId,
    ExecutionSpec,
    ExecutionStatus,
    ParticipantId,
    Result,
    intervention_targets,
)


@dataclass(frozen=True, slots=True)
class ActionBatch:
    """Hold one participant's validated actions and optional dispatch identity."""

    participant_id: ParticipantId
    session: ActorSession
    actions: tuple[Action, ...]
    provider_dispatch_id: DispatchId | None = None


class CompletionPolicyFailure(RuntimeError):
    """Stop execution after a completion policy fails or returns an invalid result."""


class CompletionStopped(RuntimeError):
    """Skip completion evaluation after an operator closes the execution."""


def reset_targets(spec: ExecutionSpec) -> set[ParticipantId]:
    """Return participants whose context a reset or worker start can clear."""
    index = spec.participant_index()
    targets = {
        target
        for change in spec.interventions
        if isinstance(change, ContextReset)
        for target in intervention_targets(index, change)
    }
    targets.update(spec.worker_slots())
    return targets


def check_completion_policy(
    spec: ExecutionSpec, completion: CompletionPolicy | None
) -> None:
    expected = spec.completion_policy_digest
    if completion is None and expected is not None:
        raise ValueError("Execution requires its bound completion policy")
    if completion is not None and completion.policy_digest != expected:
        raise ValueError("Completion policy digest differs from the execution spec")


def evaluate_completion(
    engine: Engine, completion: CompletionPolicy
) -> CompletionReason | None:
    try:
        snapshot = engine.completion_snapshot()
    except AdmissionClosed as exc:
        if engine.status == ExecutionStatus.RUNNING:
            raise
        raise CompletionStopped(
            "Execution stopped before completion evaluation"
        ) from exc
    if engine.status != ExecutionStatus.RUNNING:
        raise CompletionStopped("Execution stopped before completion evaluation")
    try:
        result = _completion_result(completion.evaluate(snapshot))
    except Exception as exc:
        if isinstance(exc, CompletionPolicyFailure):
            raise
        raise CompletionPolicyFailure("Completion policy evaluation failed") from exc
    return result


def _completion_result(value: object) -> CompletionReason | None:
    if value is None:
        return None
    if not isinstance(value, CompletionReason):
        raise CompletionPolicyFailure("Completion policy returned an invalid reason")
    return value


class WallLimitExceeded(TimeoutError):
    """Stop further work after the local emergency wall limit."""


def _check_deadline(deadline: float, clock: Callable[[], float]) -> None:
    if clock() >= deadline:
        raise WallLimitExceeded("Execution reached its local wall limit")


def execute_ordered_actions(
    engine: Engine,
    batches: Mapping[ParticipantId, ActionBatch],
    *,
    execution_id: ExecutionId,
    deadline: float,
    clock: Callable[[], float],
) -> tuple[Result, ...]:
    """Apply batches in the recorded round order; check the deadline around each.

    Actions have passed identity validation. A failure keeps the action
    identity and the known provider dispatch identity in its wrapper and cause.
    """
    results: list[Result] = []
    for participant in engine.round_order():
        batch = batches.get(participant)
        if batch is None:
            continue
        for action in batch.actions:
            _check_deadline(deadline, clock)
            try:
                results.append(engine.execute(batch.session, action))
            except Exception as exc:
                raise ActionFailure(
                    "World action execution failed",
                    execution_id=execution_id,
                    participant_id=action.participant_id,
                    action_id=action.action_id,
                    provider_dispatch_id=batch.provider_dispatch_id,
                ) from exc
            _check_deadline(deadline, clock)
    return tuple(results)
