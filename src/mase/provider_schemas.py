"""Define provider accounts, dispatch records and usage totals."""

from dataclasses import dataclass
from typing import Annotated, Literal, Self
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import Field, model_validator

from mase.openrouter_protocol import catalog_rates
from mase.provider_types import (
    DispatchState,
    OpenRouterPrice,
    OpenRouterTarget,
    ParticipantBudget,
    ProviderModel,
    ProviderPrice,
    ProviderTarget,
    ProviderUsage,
)
from mase.schema_types import ActivationId
from mase.schemas import (
    ContentDigest,
    Counter,
    DispatchId,
    ExecutionId,
    ParticipantId,
    ResourceId,
    ViewId,
)

type ProviderSource = Literal["manual", "fixture", "network"]
type HttpStatus = Annotated[int, Field(ge=100, le=599)]
type RequestId = Annotated[str, Field(min_length=1, max_length=256)]

DISPATCH_NAMESPACE = uuid5(NAMESPACE_URL, "https://mase.invalid/dispatch")


def dispatch_id_for(
    execution_id: ExecutionId,
    participant_id: ParticipantId,
    round_number: int,
    step: int,
    attempt: int,
) -> DispatchId:
    """Return the derived identity of one model request.

    Resume finds a retained request by this key, so it never needs a random
    identity.
    """
    return DispatchId(
        uuid5(
            DISPATCH_NAMESPACE,
            f"{execution_id}:{participant_id}:{round_number}:{step}:{attempt}",
        )
    )


class ProviderAccount(ProviderModel):
    """Bind one participant to a provider target, budget and price."""

    payer_id: ResourceId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    source: ProviderSource = "manual"
    target: ProviderTarget
    budget: ParticipantBudget
    price: ProviderPrice

    @property
    def participant_id(self) -> ParticipantId:
        return self.budget.participant_id

    @model_validator(mode="after")
    def bind_price_to_target(self) -> Self:
        if self.price.model != self.target.model:
            raise ValueError("Price schedule model must match the provider target")
        if isinstance(self.target, OpenRouterTarget):
            if (
                not isinstance(self.price, OpenRouterPrice)
                or self.price.catalog_digest != self.target.catalog_digest
                or self.price.maximum_input_tokens != self.target.max_input_tokens
            ):
                raise ValueError("Gateway target and price must bind the same catalog")
            schedule = {
                "prompt": self.price.input_nanodollars_per_million_tokens,
                "input_cache_read": self.price.cache_read_nanodollars_per_million_tokens,
                "input_cache_write": self.price.cache_write_nanodollars_per_million_tokens,
                "completion": self.price.output_nanodollars_per_million_tokens,
                "request": self.price.request_nanodollars,
            }
            record = self.target.catalog_record
            # A schedule with the rates of every override reserves more than
            # the request limit needs, and stays safe.
            if schedule not in (
                catalog_rates(record, self.target.max_input_tokens),
                catalog_rates(record),
            ):
                raise ValueError("Gateway rates differ from the retained catalog")
        elif isinstance(self.price, OpenRouterPrice):
            raise ValueError("Gateway prices require a gateway target")
        return self


class DispatchRecord(ProviderModel):
    """Hold the whole state of one model request.

    Request and response bodies are stored once as blobs and named by digest.
    A reservation holds `reserved_*` until a complete response replaces it
    with actual usage, or a cancellation releases it.
    """

    dispatch_id: DispatchId
    execution_id: ExecutionId
    participant_id: ParticipantId
    view_id: ViewId
    round: Counter
    step: Annotated[int, Field(ge=0, le=64)]
    attempt: Counter
    duration_ms: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None = None
    payer_id: ResourceId | None = None
    activation_id: ActivationId | None = None
    count_method: Literal["provider", "byte_bound"]
    state: DispatchState
    request_digest: ContentDigest
    request_bytes: Counter
    input_tokens: Counter | None = None
    reserved_output_tokens: Counter = 0
    reserved_cost_nanodollars: Counter = 0
    count_status: HttpStatus | None = None
    http_status: HttpStatus | None = None
    provider_request_id: RequestId | None = None
    response_digest: ContentDigest | None = None
    response_bytes: Counter = 0
    response_complete: bool = False
    usage: ProviderUsage | None = None
    cost_nanodollars: Counter | None = None
    usage_evidence: Annotated[str, Field(min_length=1, max_length=4096)] | None = None
    overrun: bool = False
    reason: ResourceId | None = None


# Requests in these states can keep a reservation whose charge is unknown.
_RESERVING = frozenset(
    {
        DispatchState.RESERVED,
        DispatchState.DISPATCHED,
        DispatchState.UNKNOWN,
        DispatchState.COMPLETED,
        DispatchState.REJECTED,
    }
)


def unresolved_charge(record: DispatchRecord) -> bool:
    """Return whether a request keeps a reservation whose charge is unknown."""
    return record.state in _RESERVING and record.cost_nanodollars is None


def input_tokens(record: DispatchRecord) -> int | None:
    """Return reported input tokens or the initial estimate if usage is unknown.

    For OpenRouter, MASE estimates the count from the size of the request.
    """
    return record.input_tokens if record.usage is None else record.usage.input_tokens


def usage_contribution(record: DispatchRecord) -> tuple[int, int, int, int]:
    """Return the calls, input, output and cost that one record adds to totals.

    A request that never reached the provider adds nothing, and neither does
    a refused request with a known zero charge. A sent request adds actual
    usage when known, otherwise its reservation. Reserved, sent and unknown
    requests add their reservation.
    """
    state = record.state
    if state in {
        DispatchState.COUNTING,
        DispatchState.COUNTED,
        DispatchState.COUNT_FAILED,
        DispatchState.CANCELLED,
    }:
        return (0, 0, 0, 0)
    if (
        state is DispatchState.REJECTED
        and record.usage is None
        and record.cost_nanodollars == 0
    ):
        return (0, 0, 0, 0)
    input_tokens = record.input_tokens or 0
    if (
        state in {DispatchState.COMPLETED, DispatchState.REJECTED}
        and record.usage is not None
    ):
        return (
            1,
            record.usage.input_tokens,
            record.usage.output_tokens,
            record.cost_nanodollars
            if record.cost_nanodollars is not None
            else record.reserved_cost_nanodollars,
        )
    return (
        1,
        input_tokens,
        record.reserved_output_tokens,
        record.reserved_cost_nanodollars,
    )


@dataclass(frozen=True, slots=True)
class BudgetTotals:
    calls: int = 0
    counts: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_nanodollars: int = 0


def parse_dispatch_id(value: str) -> DispatchId:
    return DispatchId(UUID(value))
