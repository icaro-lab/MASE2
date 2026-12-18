"""Pace provider requests: run turns in parallel and back off on rate limits.

A run starts with every model turn in flight at once, or with the declared
concurrency cap. An HTTP 429 answer halves the concurrency that the controller
admits and pauses new requests until the provider's `Retry-After` time. Steady
success restores the concurrency. A declared `RateLimit` also paces requests in
advance with token buckets. Pacing changes only when a request is sent, never
its bytes.

Runs in one process that use the same transport at the same time share its
pacing, because they share its provider limits. Each run keeps a summary of
the answers to its own requests.
"""

import asyncio
from collections.abc import AsyncGenerator, Callable, Generator, Iterable
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from time import monotonic

from mase.request_pool import RequestPool
from mase.run_outcomes import PacingSummary
from mase.run_settings import MAX_RETRY_AFTER_SECONDS, RateLimit

# Successes in a row before the controller admits more requests again.
RECOVERY_SUCCESSES = 20
# Each recovery admits this share of the ceiling more, at least one request.
RECOVERY_GROWTH_PERCENT = 25


@dataclass(slots=True)
class _Bucket:
    """Restore `capacity` units per minute. Each new request uses units."""

    capacity: int
    level: float
    updated: float

    def refill(self, now: float) -> None:
        self.level = min(
            float(self.capacity),
            self.level + (now - self.updated) * self.capacity / 60.0,
        )
        self.updated = now

    def wait(self, units: int, now: float) -> float:
        """Return the seconds until `units` are available."""
        self.refill(now)
        needed = units - self.level
        return 0.0 if needed <= 0 else needed * 60.0 / self.capacity


@dataclass(slots=True)
class Pacing:
    """Use the supplied time to decide when a request can start.

    `allowed` limits concurrent requests. None removes the limit.
    `cap` is the declared ceiling; None means no ceiling.
    """

    cap: int | None
    rate: RateLimit | None = None
    allowed: int | None = None
    in_flight: int = 0
    paused_until: float = 0.0
    successes: int = 0
    throttles_in_row: int = 0
    # The highest number of concurrent requests before the last throttle.
    peak: int = 0
    _requests: _Bucket | None = None
    _tokens: _Bucket | None = None
    clock: Callable[[], float] = monotonic
    pool: RequestPool | None = None
    users: int = 0
    changed: asyncio.Condition = field(init=False)
    admission: asyncio.Lock = field(default_factory=asyncio.Lock)

    def __post_init__(self) -> None:
        self.allowed = self.cap
        self.changed = self.pool.changed if self.pool else asyncio.Condition()
        if self.rate is not None:
            if self.rate.requests_per_minute is not None:
                self._requests = _Bucket(
                    self.rate.requests_per_minute, self.rate.requests_per_minute, 0.0
                )
            if self.rate.tokens_per_minute is not None:
                self._tokens = _Bucket(
                    self.rate.tokens_per_minute, self.rate.tokens_per_minute, 0.0
                )

    def inherit_balance(self, previous: "Pacing") -> None:
        self._requests = previous._requests
        self._tokens = previous._tokens

    def delay(self, now: float, tokens: int) -> float | None:
        """Return the wait in seconds, or None if another request must finish first."""
        if self.allowed is not None and self.in_flight >= self.allowed:
            return None
        waits = [self.paused_until - now]
        for bucket, units in ((self._requests, 1), (self._tokens, tokens)):
            if bucket is not None:
                if bucket.updated == 0.0:
                    bucket.updated = now
                waits.append(bucket.wait(units, now))
        return max(0.0, *waits)

    def admit(self, now: float, tokens: int) -> None:
        for bucket, units in ((self._requests, 1), (self._tokens, tokens)):
            if bucket is not None:
                bucket.refill(now)
                bucket.level -= units
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)

    def release(self) -> None:
        self.in_flight -= 1

    def observe(
        self, now: float, status: int | None, retry_after: float | None
    ) -> float | None:
        """Adjust the request limit after a provider response.

        Return the pause that a 429 answer starts, or None for other answers.
        """
        if status == 429:
            self.successes = 0
            self.throttles_in_row += 1
            current = self.allowed if self.allowed is not None else self.peak
            self.allowed = max(1, current // 2)
            pause = (
                min(retry_after, MAX_RETRY_AFTER_SECONDS)
                if retry_after is not None
                else min(
                    2.0 ** min(self.throttles_in_row - 1, 6), MAX_RETRY_AFTER_SECONDS
                )
            )
            self.paused_until = max(self.paused_until, now + pause)
            return pause
        if status is None or not 200 <= status < 300:
            return None
        self.throttles_in_row = 0
        self.successes += 1
        if self.successes < RECOVERY_SUCCESSES or self.allowed is None:
            return None
        self.successes = 0
        ceiling = self.cap if self.cap is not None else self.peak
        step = max(1, ceiling * RECOVERY_GROWTH_PERCENT // 100)
        restored = self.allowed + step
        if restored >= ceiling:
            self.allowed = self.cap
        else:
            self.allowed = restored


class RequestTooLarge(ValueError):
    """The token allowance cannot cover this request even after a full minute."""


class PacingDeadlineExpired(Exception):
    """The request timed out while waiting to be sent."""


class RateController:
    """Admit one run's requests through the pacing of its transport.

    Without `gate`, the controller paces alone. `shared_pacer` gives the runs
    that use one transport at the same time controllers with one gate.
    """

    def __init__(
        self,
        cap: int | None = None,
        rate: RateLimit | None = None,
        *,
        clock: Callable[[], float] = monotonic,
        gate: Pacing | None = None,
    ) -> None:
        self.pacing = gate if gate is not None else Pacing(cap, rate, clock=clock)
        self.summary = PacingSummary()
        self.too_large = False

    def for_run(self) -> "RateController":
        """Share the queue and keep separate response counts for one run."""
        return RateController(gate=self.pacing)

    @property
    def attached(self) -> bool:
        return self.pacing.users > 0

    @asynccontextmanager
    async def slot(
        self,
        tokens: int = 0,
        *,
        deadline: float | None = None,
        clock: Callable[[], float] = monotonic,
    ) -> AsyncGenerator[None]:
        """Wait until the limits allow the request to start."""
        gate = self.pacing
        rate = gate.rate
        if (
            rate
            and rate.tokens_per_minute is not None
            and tokens > rate.tokens_per_minute
        ):
            self.too_large = True
            raise RequestTooLarge(
                f"The request needs {tokens} tokens. The rate permits {rate.tokens_per_minute} per minute."
            )
        try:
            async with asyncio.timeout(
                None if deadline is None else max(0.0, deadline - clock())
            ):
                async with gate.admission, gate.changed:
                    while True:
                        if deadline is not None and deadline <= clock():
                            raise PacingDeadlineExpired
                        wait = gate.delay(gate.clock(), tokens)
                        if wait == 0.0 and gate.pool is not None:
                            wait = gate.pool.delay()
                        if wait == 0.0:
                            break
                        try:
                            async with asyncio.timeout(wait):
                                await gate.changed.wait()
                        except TimeoutError:
                            pass
                    gate.admit(gate.clock(), tokens)
                    if gate.pool is not None:
                        gate.pool.admit()
        except TimeoutError as exc:
            raise PacingDeadlineExpired from exc
        try:
            yield
        finally:
            async with gate.changed:
                gate.release()
                if gate.pool is not None:
                    gate.pool.release()
                gate.changed.notify_all()

    async def observe(self, status: int | None, retry_after: float | None) -> None:
        """Record one provider answer and wake waiting requests."""
        gate = self.pacing
        async with gate.changed:
            pause = gate.observe(gate.clock(), status, retry_after)
            gate.changed.notify_all()
        if pause is None:
            return
        allowed = gate.allowed
        least = self.summary.min_concurrency
        self.summary = PacingSummary(
            throttled_responses=self.summary.throttled_responses + 1,
            longest_pause_seconds=max(self.summary.longest_pause_seconds, pause),
            min_concurrency=allowed
            if least is None or allowed is None
            else min(least, allowed),
        )


# Stateless third-party transports can disallow attributes. Keep a gate for
# those objects only while they are in use. Native clients own their gate.
_active: dict[int, Pacing] = {}
_GATE_ATTRIBUTE = "_mase_gate"


def _gate_for(client: object) -> Pacing | None:
    gate = getattr(client, _GATE_ATTRIBUTE, None)
    return gate if isinstance(gate, Pacing) else _active.get(id(client))


def check_shared_pacing(
    transports: Iterable[object], cap: int | None, rate: RateLimit | None
) -> None:
    for client in transports:
        gate = _gate_for(client)
        if gate and gate.users and (gate.cap, gate.rate) != (cap, rate):
            raise ValueError(
                "Runs that use one transport at the same time need the same "
                "max_concurrent_requests and rate_limit."
            )


@contextmanager
def shared_pacer(
    transport: object,
    cap: int | None,
    rate: RateLimit | None,
    *,
    clock: Callable[[], float] = monotonic,
) -> Generator[RateController]:
    """Share one queue and rate allowance for the lifetime of the client."""
    check_shared_pacing((transport,), cap, rate)
    gate = _gate_for(transport)
    if gate is None or (gate.cap, gate.rate) != (cap, rate):
        pool = getattr(transport, "request_pool", None)
        if pool is not None and not isinstance(pool, RequestPool):
            raise TypeError("Expected a RequestPool")
        pacing = Pacing(cap, rate, clock=clock, pool=pool)
        if gate and gate.rate == rate:
            pacing.inherit_balance(gate)
        gate = pacing
        try:
            setattr(transport, _GATE_ATTRIBUTE, gate)
        except (AttributeError, TypeError):
            _active[id(transport)] = gate
    gate.users += 1
    try:
        yield RateController(gate=gate)
    finally:
        gate.users -= 1
        if gate.users == 0:
            _active.pop(id(transport), None)


def combined(summaries: Iterable[PacingSummary]) -> PacingSummary:
    """Return one summary for the pacers of several transports."""
    result = PacingSummary()
    for item in summaries:
        least = [
            value for value in (result.min_concurrency, item.min_concurrency) if value
        ]
        result = PacingSummary(
            throttled_responses=result.throttled_responses + item.throttled_responses,
            longest_pause_seconds=max(
                result.longest_pause_seconds, item.longest_pause_seconds
            ),
            min_concurrency=min(least) if least else None,
        )
    return result
