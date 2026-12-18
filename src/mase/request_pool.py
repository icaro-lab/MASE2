"""Limit requests across transports that share an account."""

import asyncio
from time import monotonic

from mase.encoding import JsonValue
from mase.provider_errors import BudgetPaused, ProviderAccountUnavailable


class RequestPool:
    """Share capacity across model routes on one event loop.

    Each transport keeps its own pacing. This additional limit admits
    requests before dispatch, including retries. With a request rate, space
    admissions evenly so an idle pool cannot accumulate a burst.
    """

    def __init__(
        self, *, max_concurrent_requests: int, requests_per_minute: int | None = None
    ) -> None:
        if type(max_concurrent_requests) is not int or max_concurrent_requests < 1:
            raise ValueError("max_concurrent_requests must be a positive integer")
        if requests_per_minute is not None and (
            type(requests_per_minute) is not int or requests_per_minute < 1
        ):
            raise ValueError("requests_per_minute must be a positive integer")
        self._limit = max_concurrent_requests
        self._rpm = requests_per_minute
        self._interval = 60.0 / requests_per_minute if requests_per_minute else 0.0
        self._ready_at = 0.0
        self._loop: asyncio.AbstractEventLoop | None = None
        self.changed = asyncio.Condition()
        self.in_flight = 0
        self.peak = 0
        self.started = 0
        self.throttles = 0

    @property
    def limits(self) -> dict[str, int | None]:
        return {
            "max_concurrent_requests": self._limit,
            "requests_per_minute": self._rpm,
        }

    def delay(self) -> float | None:
        """Return the wait in seconds, or None if another request must finish first."""
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif loop is not self._loop:
            raise RuntimeError("Use one event loop per request pool")
        if self.in_flight >= self._limit:
            return None
        return max(0.0, self._ready_at - monotonic())

    def admit(self) -> None:
        """Called only while holding the shared condition after both checks."""
        self.in_flight += 1
        self.started += 1
        self.peak = max(self.peak, self.in_flight)
        self._ready_at = monotonic() + self._interval

    def release(self) -> None:
        self.in_flight -= 1

    def throttle(self, seconds: float) -> None:
        """Extend the common wait only for a confirmed account-wide refusal."""
        self.throttles += 1
        self._ready_at = max(self._ready_at, monotonic() + seconds)


class StudyRequests:
    """Reserve each attempt before it can reach the provider, on one event loop."""

    def __init__(self, limit: int | None, spent: int, max_concurrent_runs: int) -> None:
        self.max_concurrent_runs = max_concurrent_runs
        self.peak = self.in_flight = self.started = self.retries = 0
        self.wait_seconds = 0.0
        self.limit = limit
        self.spent = spent
        self.held = 0
        self.changed = asyncio.Event()
        self.exhausted = False
        self.account_unavailable = False

    @property
    def stopped(self) -> bool:
        return self.exhausted or self.account_unavailable

    def stop(self, *, account: bool = False) -> None:
        if account:
            self.account_unavailable = True
        else:
            self.exhausted = True
        self.changed.set()

    @property
    def over_limit(self) -> bool:
        return self.limit is not None and self.spent + self.held > self.limit

    def check_dispatch(self) -> None:
        """A response can change the remaining budget while a request waits."""
        if self.account_unavailable:
            raise ProviderAccountUnavailable(
                "The provider account cannot pay for requests."
            )
        if self.over_limit:
            self.stop()
            raise BudgetPaused(
                "Reported spending leaves too little for the queued requests."
            )

    async def reserve(self, amount: int, seconds: float) -> None:
        self.check_dispatch()
        if self.limit is None:
            self.held += amount
            return
        async with asyncio.timeout(seconds):
            while self.spent + self.held + amount > self.limit:
                if self.spent + amount > self.limit:
                    self.stop()
                    raise BudgetPaused(
                        "The study budget cannot cover the next request."
                    )
                self.changed.clear()
                await self.changed.wait()
                self.check_dispatch()
            self.held += amount

    def settle(self, reserved: int, charged: int) -> None:
        self.held -= reserved
        self.spent += charged
        if self.over_limit:
            self.exhausted = True
        self.changed.set()

    def report(self, planned: int, returned: int) -> dict[str, JsonValue]:
        return {
            "max_concurrent_runs": self.max_concurrent_runs,
            "cost_nanodollars": self.spent,
            "requests": self.started,
            "retries": self.retries,
            "peak_concurrent_requests": self.peak,
            "request_wait_seconds": self.wait_seconds,
            "budget_exhausted": self.exhausted,
            "account_unavailable": self.account_unavailable,
            "planned": planned,
            "returned": returned,
        }
