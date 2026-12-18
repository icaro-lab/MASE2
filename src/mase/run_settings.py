"""Define settings that remain fixed across execution and recovery."""

from typing import Annotated

from pydantic import Field

from mase.schema_types import Counter, PositiveCounter, WireModel

MAX_RETRY_AFTER_SECONDS = 60.0
DEFAULT_TRANSCRIPTS = True
DEFAULT_KEEP_STATE = False
DEFAULT_RESUMABLE = False


class RateLimit(WireModel):
    """Declare a provider's published rate limits, when the author knows them."""

    requests_per_minute: PositiveCounter | None = None
    tokens_per_minute: PositiveCounter | None = None


class RunSettings(WireModel):
    turn_timeout_seconds: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 600.0
    # Each transport has its own limit. None runs every model
    # turn of a round at once; HTTP 429 answers then lower the concurrency.
    max_concurrent_requests: PositiveCounter | None = None
    # Retries after server errors, connection failures, count failures, and
    # complete responses whose body reports that the provider failed. HTTP 429
    # answers retry until the turn deadline or the budget ends.
    provider_retries: Counter = 3
    # Retries of a model's first step when the model returns neither a tool
    # call nor text although it can act. MASE sends the same request again;
    # the model never sees the empty response. With 0, the turn ends with
    # `no_output`.
    empty_response_retries: Annotated[int, Field(ge=0, le=10)] = Field(
        default=0, exclude_if=lambda value: value == 0
    )
    # Retries of a usable response that lacks an answer the protocol needs:
    # a controlled participant's texts, or a due record write. MASE sends the
    # same request again; the model never sees the response. None uses
    # `provider_retries`.
    answer_retries: Annotated[int, Field(ge=0, le=10)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Retries of a sent request whose outcome is unknown, for example after a
    # timeout, while the turn runs. The unknown request keeps its cost
    # reservation, so each retry can add a charge.
    unknown_retries: Annotated[int, Field(ge=0, le=10)] = Field(
        default=0, exclude_if=lambda value: value == 0
    )
    rate_limit: RateLimit | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def answer_limit(self) -> int:
        """Return the retries of a response without a needed answer."""
        return (
            self.provider_retries
            if self.answer_retries is None
            else self.answer_retries
        )
