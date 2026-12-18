"""Validate the selected provider target and finite accounting inputs."""

from datetime import date
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import BeforeValidator, Field, JsonValue, model_validator

from mase.capacity import MAX_PROVIDER_BODY_BYTES
from mase.encoding import canonical_bytes, digest
from mase.schemas import (
    MAX_SAFE_INTEGER,
    Counter,
    ExecutionId,
    ParticipantId,
    PositiveCounter,
    ResourceId,
    WireModel,
)

TOKENS_PER_MILLION = 1_000_000
SHORT_CONTEXT_INPUT_LIMIT = 272_000
MODEL_OUTPUT_LIMIT = 128_000


class ProviderUnavailable(ValueError):
    """Report a provider operation that cannot proceed in its current state."""


class BudgetExhausted(ProviderUnavailable):
    """Report a request that a participant or payer budget cannot cover."""


class BudgetHeld(BudgetExhausted):
    """Report a request that a shared budget can cover once requests settle.

    Requests in flight hold their reservations. When they settle, each keeps
    at least its call and may free the rest, so the request can fit later.
    """


class AccountingCapacityExhausted(ProviderUnavailable):
    """Report a request that the accounting log has no room to record."""


class InputLimit(ProviderUnavailable):
    """Report a request above the target's byte or token limit."""


class ProviderAdmissionClosed(ProviderUnavailable):
    """Report a request made after the run stopped accepting requests."""


def _integer(value: object) -> object:
    if type(value) is not int:
        raise ValueError("Value must be an integer")
    return value


def _boolean(value: object) -> object:
    if type(value) is not bool:
        raise ValueError("Provider flag must be a boolean")
    return value


type DisabledFlag = Annotated[Literal[False], BeforeValidator(_boolean)]
type _Backend = Annotated[
    str, Field(min_length=1, max_length=200, pattern=r"^[a-zA-Z0-9._/-]+$")
]


class ProviderModel(WireModel):
    schema_version: Annotated[Literal[1], BeforeValidator(_integer)] = 1


class ResolvedTarget(ProviderModel):
    """Declare finite bounds that require separate transport and token qualification."""

    provider: Literal["openai"] = "openai"
    api: Literal["responses"] = "responses"
    endpoint: Literal["https://api.openai.com/v1/responses"] = (
        "https://api.openai.com/v1/responses"
    )
    model: Literal["gpt-6-luna", "gpt-5.6-luna"] = "gpt-6-luna"
    reasoning_effort: Literal["low"] = "low"
    service_tier: Literal["default"] = "default"
    store: DisabledFlag = False
    background: DisabledFlag = False
    follow_redirects: DisabledFlag = False
    max_retries: Annotated[int, Field(ge=0, le=0)] = 0
    max_input_tokens: Annotated[int, Field(ge=1, le=SHORT_CONTEXT_INPUT_LIMIT)]
    max_output_tokens: Annotated[int, Field(ge=1, le=MODEL_OUTPUT_LIMIT)]
    max_request_bytes: Annotated[int, Field(ge=1, le=MAX_PROVIDER_BODY_BYTES)]
    max_response_bytes: Annotated[int, Field(ge=1, le=MAX_PROVIDER_BODY_BYTES)]
    timeout_seconds: PositiveCounter


class ParticipantBudget(ProviderModel):
    """Bound one participant's provider calls, tokens and cost."""

    execution_id: ExecutionId
    participant_id: ParticipantId
    max_calls: Counter
    max_input_tokens: Counter
    max_output_tokens: Counter
    max_cost_nanodollars: Counter


class PriceSchedule(ProviderModel):
    """Record short-context rates in USD nanodollars per million tokens.

    Broader contexts require a separately qualified price configuration.
    """

    version: ResourceId
    maximum_input_tokens: Annotated[Literal[272000], BeforeValidator(_integer)] = 272000
    source_date: date
    source_url: Literal[
        "https://developers.openai.com/api/docs/pricing",
        "https://developers.openai.com/api/docs/models/gpt-6-luna",
    ] = "https://developers.openai.com/api/docs/pricing"
    model: Literal["gpt-6-luna", "gpt-5.6-luna"] = "gpt-6-luna"
    input_nanodollars_per_million_tokens: Counter
    cache_read_nanodollars_per_million_tokens: Counter
    cache_write_nanodollars_per_million_tokens: Counter
    output_nanodollars_per_million_tokens: Counter


type ReasoningEffort = Literal["none", "minimal", "low", "medium", "high"]
DEFAULT_REASONING_EFFORT: ReasoningEffort = "low"


class OpenRouterTarget(WireModel):
    """Bind a Responses model to one catalog endpoint and finite limits."""

    schema_version: Annotated[Literal[1], BeforeValidator(_integer)] = 1
    provider: Literal["openrouter"] = "openrouter"
    api: Literal["responses"] = "responses"
    endpoint: Literal["https://openrouter.ai/api/v1/responses"] = (
        "https://openrouter.ai/api/v1/responses"
    )
    model: Annotated[
        str,
        Field(
            min_length=3, max_length=200, pattern=r"^[a-zA-Z0-9._-]+/[a-zA-Z0-9._-]+$"
        ),
    ]
    backend: _Backend
    excluded_backends: Annotated[tuple[_Backend, ...], Field(max_length=256)] = Field(
        default=(), exclude_if=lambda value: not value
    )
    backend_name: Annotated[str, Field(min_length=1, max_length=200)]
    catalog_digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    catalog_record: dict[str, JsonValue]
    supported_parameters: tuple[
        Annotated[str, Field(min_length=1, max_length=100)], ...
    ]
    reasoning_effort: ReasoningEffort = DEFAULT_REASONING_EFFORT
    service_tier: Literal["default", "flex", "priority"] = "default"
    store: DisabledFlag = False
    background: DisabledFlag = False
    follow_redirects: DisabledFlag = False
    max_retries: Annotated[int, Field(ge=0, le=0)] = 0
    max_input_tokens: Annotated[int, Field(ge=1, le=10_000_000)]
    max_output_tokens: Annotated[int, Field(ge=1, le=1_000_000)]
    max_request_bytes: Annotated[int, Field(ge=1, le=MAX_PROVIDER_BODY_BYTES)]
    max_response_bytes: Annotated[int, Field(ge=1, le=MAX_PROVIDER_BODY_BYTES)]
    timeout_seconds: PositiveCounter
    count_method: Literal["byte_bound"] = "byte_bound"

    @property
    def upstream_model(self) -> str:
        return str(self.catalog_record.get("name", self.model)).split(" | ")[-1]

    @model_validator(mode="after")
    def require_tools(self) -> Self:
        record = self.catalog_record
        tier = record.get("service_tier") or "default"
        if tier == "fast":
            tier = "priority"
        if tier != self.service_tier:
            raise ValueError("Service tier differs from the retained endpoint")
        context_length = record.get("context_length")
        if self.excluded_backends != tuple(sorted(set(self.excluded_backends))) or any(
            not tag.startswith(self.backend + "/") for tag in self.excluded_backends
        ):
            raise ValueError(
                "Endpoint exclusions must be sorted, unique descendants of the backend"
            )
        if (
            len(canonical_bytes(record)) > 65_536
            or digest(record) != self.catalog_digest
            or record.get("model_id") != self.model
            or record.get("tag") != self.backend
            or record.get("provider_name") != self.backend_name
            or type(context_length) is not int
            or self.max_input_tokens > context_length
            or record.get("supported_parameters") != list(self.supported_parameters)
        ):
            raise ValueError(
                "OpenRouter target differs from its retained catalog record"
            )
        output_limit = record.get("max_completion_tokens")
        if type(output_limit) is not int or self.max_output_tokens > output_limit:
            raise ValueError("Output limit exceeds the selected endpoint limit")
        if not {"tools", "tool_choice", "reasoning"} <= set(self.supported_parameters):
            raise ValueError("Endpoint must support tools, tool choice, and reasoning")
        return self


class OpenRouterPrice(WireModel):
    """Retain upper catalog rates; actual charges require gateway cost evidence."""

    schema_version: Annotated[Literal[1], BeforeValidator(_integer)] = 1
    version: ResourceId
    maximum_input_tokens: PositiveCounter
    source_date: date
    source_url: Annotated[
        str,
        Field(
            pattern=r"^https://openrouter\.ai/api/v1/models/[a-zA-Z0-9._-]+/[a-zA-Z0-9._-]+/endpoints$"
        ),
    ]
    catalog_digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    model: Annotated[str, Field(min_length=3, max_length=200)]
    input_nanodollars_per_million_tokens: Counter
    cache_read_nanodollars_per_million_tokens: Counter
    cache_write_nanodollars_per_million_tokens: Counter
    output_nanodollars_per_million_tokens: Counter
    request_nanodollars: Counter = 0


type ProviderTarget = ResolvedTarget | OpenRouterTarget
type ProviderPrice = PriceSchedule | OpenRouterPrice


class _UsageFields(WireModel):
    """Retain unknown detail as None; reasoning tokens are included in output."""

    input_tokens: Counter
    output_tokens: Counter
    cache_read_tokens: Counter | None = None
    cache_write_tokens: Counter | None = None
    reasoning_tokens: Counter | None = None

    @model_validator(mode="after")
    def check_token_categories(self) -> Self:
        known_cached = sum(
            count
            for count in (self.cache_read_tokens, self.cache_write_tokens)
            if count is not None
        )
        if known_cached > self.input_tokens:
            raise ValueError("Cache token categories exceed total input tokens")
        if (
            self.reasoning_tokens is not None
            and self.reasoning_tokens > self.output_tokens
        ):
            raise ValueError("Reasoning tokens exceed total output tokens")
        return self


class ActualUsage(_UsageFields):
    schema_version: Annotated[Literal[1], BeforeValidator(_integer)] = 1


class OpenRouterUsage(_UsageFields):
    schema_version: Annotated[Literal[1], BeforeValidator(_integer)] = 1
    reported_cost_nanodollars: Counter | None = None


type ProviderUsage = ActualUsage | OpenRouterUsage


class DispatchState(StrEnum):
    """Name the states of one model request.

    `counting` and `counted` precede the reservation. `rejected` is a complete
    response that is not a generation (an HTTP error). `unknown` keeps its
    reservation. `completed`, `rejected`, `cancelled`, `count_failed` and
    `unknown` are terminal.
    """

    COUNTING = "counting"
    COUNTED = "counted"
    COUNT_FAILED = "count_failed"
    RESERVED = "reserved"
    DISPATCHED = "dispatched"
    COMPLETED = "completed"
    REJECTED = "rejected"
    UNKNOWN = "unknown"
    CANCELLED = "cancelled"


TERMINAL_STATES = frozenset(
    {
        DispatchState.COMPLETED,
        DispatchState.REJECTED,
        DispatchState.UNKNOWN,
        DispatchState.CANCELLED,
        DispatchState.COUNT_FAILED,
    }
)

# The provider refuses these requests before any model runs: the credential,
# the account balance, or the key limit does not admit them. They cost nothing.
# Other HTTP errors can come after a model has run, so they keep the reservation.
REFUSED_STATUSES = frozenset({401, 402, 403})


class UnknownUsage(ValueError):
    """Keep the reservation until the provider supplies the missing usage detail."""


def _count(value: int) -> int:
    if type(value) is not int or not 0 <= value <= MAX_SAFE_INTEGER:
        raise ValueError("Token count must be a nonnegative safe integer")
    return value


def _priced_input_tokens(price: ProviderPrice, count: int) -> int:
    tokens = _count(count)
    if tokens > price.maximum_input_tokens:
        raise ValueError("Input token count exceeds the price schedule context limit")
    return tokens


def _rounded_cost(weighted_tokens: int) -> int:
    cost = (weighted_tokens + TOKENS_PER_MILLION - 1) // TOKENS_PER_MILLION
    if cost > MAX_SAFE_INTEGER:
        raise ValueError("Estimated cost exceeds the safe integer range")
    return cost


def maximum_cost_nanodollars(
    price: ProviderPrice, *, input_tokens: int, output_tokens: int
) -> int:
    """Reserve at the highest input rate and round upward once per request."""
    highest_input_rate = max(
        price.input_nanodollars_per_million_tokens,
        price.cache_read_nanodollars_per_million_tokens,
        price.cache_write_nanodollars_per_million_tokens,
    )
    return _rounded_cost(
        _priced_input_tokens(price, input_tokens) * highest_input_rate
        + _count(output_tokens) * price.output_nanodollars_per_million_tokens
    ) + (price.request_nanodollars if isinstance(price, OpenRouterPrice) else 0)


def actual_cost_nanodollars(price: ProviderPrice, usage: ProviderUsage) -> int:
    """Estimate the charge from reported categories, rounding upward per request."""
    _priced_input_tokens(price, usage.input_tokens)
    if isinstance(price, OpenRouterPrice):
        if (
            not isinstance(usage, OpenRouterUsage)
            or usage.reported_cost_nanodollars is None
        ):
            raise UnknownUsage("Gateway charge is unavailable")
        return usage.reported_cost_nanodollars
    if isinstance(usage, OpenRouterUsage):
        raise ValueError("Gateway usage requires a gateway price schedule")
    if usage.cache_read_tokens is None or usage.cache_write_tokens is None:
        raise UnknownUsage("Input cache categories are incomplete")
    uncached = usage.input_tokens - usage.cache_read_tokens - usage.cache_write_tokens
    return _rounded_cost(
        uncached * price.input_nanodollars_per_million_tokens
        + usage.cache_read_tokens * price.cache_read_nanodollars_per_million_tokens
        + usage.cache_write_tokens * price.cache_write_nanodollars_per_million_tokens
        + usage.output_tokens * price.output_nanodollars_per_million_tokens
    )
