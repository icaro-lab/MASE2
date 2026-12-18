"""Carry trusted identity values with runner failures."""

from mase.schemas import ActionId, DispatchId, ExecutionId, ParticipantId


class ExecutionFailure(RuntimeError):
    """Report a runner failure with the known execution and actor identities."""

    def __init__(
        self,
        message: str,
        *,
        execution_id: ExecutionId | None = None,
        participant_id: ParticipantId | None = None,
        action_id: ActionId | None = None,
        provider_dispatch_id: DispatchId | None = None,
    ) -> None:
        super().__init__(message)
        self.execution_id = execution_id
        self.participant_id = participant_id
        self.action_id = action_id
        self.provider_dispatch_id = provider_dispatch_id


class PolicyFailure(ExecutionFailure):
    """Stop execution after a scripted policy fails or returns invalid actions."""


class ActionFailure(ExecutionFailure):
    """Stop execution after an ordered world action raises an exception."""
