"""Declare shared provider limits for a fixed set of participants."""

from typing import Annotated, Self

from pydantic import Field, model_validator

from mase.capacity import MAX_PARTICIPANTS
from mase.schema_types import Counter, ParticipantId, ResourceId, WireModel


class ProviderPayerSpec(WireModel):
    """Share one set of finite provider limits among fixed members."""

    payer_id: ResourceId
    members: Annotated[
        tuple[ParticipantId, ...],
        Field(min_length=1, max_length=MAX_PARTICIPANTS, strict=False),
    ]
    max_calls: Counter
    max_preflights: Counter
    max_input_tokens: Counter
    max_output_tokens: Counter
    max_cost_nanodollars: Counter

    @model_validator(mode="after")
    def check_members(self) -> Self:
        if len(set(self.members)) != len(self.members):
            raise ValueError("Provider payer members must be unique")
        return self
