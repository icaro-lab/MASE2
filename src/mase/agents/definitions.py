"""Declare provider-backed policies and their turn outcomes."""

from dataclasses import dataclass
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from mase.encoding import JsonValue, digest
from mase.lifecycle import StopReason
from mase.provider_schemas import ProviderAccount
from mase.provider_types import OpenRouterTarget, ProviderModel
from mase.schemas import (
    Action,
    ParticipantMode,
    ParticipantSpec,
    ResourceId,
)

type DecisionStatus = Literal["completed", "failed", "unknown"]
type WriterFormat = Literal["json_schema", "json_object"]
# What the writing model of a controlled participant receives as its input.
# "update" is the whole update of the participant. "messages" is its name
# and the messages of the update, with no document, record or channel.
type WriterInput = Literal["update", "messages"]


class LivePolicyDefinition(ProviderModel):
    """Declare a model participant, its provider account and instructions."""

    account: ProviderAccount
    instructions: Annotated[str, Field(min_length=1, max_length=65_536)]

    @property
    def policy_digest(self) -> str:
        return digest(self.model_dump(mode="json"))

    def participant(
        self,
        name: str,
        *,
        active: bool = True,
        shown: tuple[ResourceId, ...] | None = None,
        max_actions_per_round: int | None = None,
        end_turn_when_spent: bool = False,
    ) -> ParticipantSpec:
        """Return the participant declaration that binds this policy."""
        return ParticipantSpec(
            participant_id=self.account.participant_id,
            name=name,
            active=active,
            mode=ParticipantMode.LIVE,
            policy_id=f"{self.account.target.provider}.responses",
            policy_version="1",
            policy_digest=self.policy_digest,
            shown=shown,
            max_actions_per_round=max_actions_per_round,
            end_turn_when_spent=end_turn_when_spent,
        )


class ControlledTextPolicyDefinition(ProviderModel):
    """Bind a provider account, writing instructions and a controller identity."""

    account: ProviderAccount
    instructions: Annotated[str, Field(min_length=1, max_length=65_536)]
    controller_digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    output_format: WriterFormat = Field(
        default="json_schema", exclude_if=lambda v: v == "json_schema"
    )
    writer_input: WriterInput = Field(
        default="update", exclude_if=lambda v: v == "update"
    )

    @model_validator(mode="after")
    def require_structured_outputs(self) -> Self:
        target = self.account.target
        capability = (
            "structured_outputs"
            if self.output_format == "json_schema"
            else "response_format"
        )
        if (
            isinstance(target, OpenRouterTarget)
            and capability not in target.supported_parameters
        ):
            raise ValueError(
                f"Controlled text requires an OpenRouter endpoint with {capability}"
            )
        return self

    @property
    def policy_digest(self) -> str:
        return digest(self.model_dump(mode="json"))

    def participant(
        self,
        name: str,
        *,
        active: bool = True,
        shown: tuple[ResourceId, ...] | None = None,
        max_actions_per_round: int | None = None,
        end_turn_when_spent: bool = False,
    ) -> ParticipantSpec:
        """Return the participant declaration that binds this policy."""
        return ParticipantSpec(
            participant_id=self.account.participant_id,
            name=name,
            active=active,
            mode=ParticipantMode.CONTROLLED,
            policy_id=f"{self.account.target.provider}.controlled_text",
            policy_version="1",
            policy_digest=self.policy_digest,
            shown=shown,
            max_actions_per_round=max_actions_per_round,
            end_turn_when_spent=end_turn_when_spent,
        )


@dataclass(frozen=True, slots=True)
class TurnOutcome:
    """Hold how a turn ended and which actions it proposed.

    `stop` names a run stop reason when the failure concerns the whole run.
    """

    status: DecisionStatus
    reason: str | None
    actions: tuple[Action, ...]
    detail: dict[str, JsonValue]
    stop: StopReason | None = None
