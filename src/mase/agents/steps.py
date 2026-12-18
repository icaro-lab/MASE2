"""Run one model step: count, reserve, send, and classify the outcome.

A step has attempts. Each attempt is one request with a derived identity. A
request that provably did not reach the model (connection refused, or a
complete HTTP 429 or 5xx answer) is retried as a new attempt, within the
retry limit and the deadlines. A complete response that the caller cannot use
is also sent again, within the caller's own limit; see `run_step`. A request
whose outcome is not known is never sent again. On resume the same code runs: a retained complete response is
reused, and a retained unknown request ends the turn as unknown (`resume_async`
has already applied the `unknown_on_resume` choice).
"""

import asyncio
import hashlib
from collections import deque
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum
from time import monotonic
from typing import Protocol, runtime_checkable

from mase.agents.pacing import PacingDeadlineExpired, RateController, RequestTooLarge
from mase.checkpoint_types import ResumeUnavailable
from mase.provider import ProviderJournal, ProviderUnavailable
from mase.provider_errors import (
    BudgetPaused,
    ProviderAccountUnavailable,
    in_flight_wait,
    key_limit,
)
from mase.provider_protocol import (
    ProtocolError,
    reports_failure,
    response_usage,
    token_count_body,
)
from mase.provider_schemas import DispatchRecord, ProviderAccount, usage_contribution
from mase.provider_types import (
    AccountingCapacityExhausted,
    BudgetExhausted,
    BudgetHeld,
    DispatchState,
    InputLimit,
    OpenRouterTarget,
    ProviderAdmissionClosed,
    ProviderUsage,
)
from mase.request_pool import StudyRequests
from mase.run_settings import MAX_RETRY_AFTER_SECONDS, RunSettings
from mase.schemas import DispatchId, ParticipantId, ViewId
from mase.transport import (
    TransportFailure,
    TransportFailureReason,
    TransportResponse,
    TransportSource,
)

RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
CONFIGURATION_STATUSES = frozenset({400, 401, 403, 404})
MAX_BACKOFF_SECONDS = 30.0
_DEFAULTS = RunSettings()


_outgoing: ContextVar[DispatchRecord] = ContextVar("mase_outgoing")


def current_dispatch() -> DispatchRecord:
    """Identify the native attempt while a transport posts a generation request.

    The journal already admitted the request. A transport may use the ID to
    reconcile its own meter after interruption. Outside that call this raises
    LookupError. Never put this metadata in model input or request headers.
    """
    return _outgoing.get().model_copy(deep=True)


@runtime_checkable
class ModelTransport(Protocol):
    @property
    def source(self) -> TransportSource: ...

    def validate_request(self, body: bytes) -> None: ...

    async def post_response(
        self, body: bytes, *, deadline: float, max_response_bytes: int
    ) -> TransportResponse: ...


@runtime_checkable
class CountTransport(ModelTransport, Protocol):
    async def post_count(
        self, body: bytes, *, deadline: float, max_response_bytes: int
    ) -> TransportResponse: ...


class StepEnd(StrEnum):
    """Name how a step ended."""

    RESPONSE = "response"
    PROVIDER_ERROR = "provider_error"
    CONFIGURATION = "provider_configuration"
    UNKNOWN = "unknown"
    UNKNOWN_AT_RESUME = "unknown_at_resume"
    BUDGET = "budget"
    INPUT_LIMIT = "input_limit"
    TIME_LIMIT = "turn_time_limit"
    ADMISSION_CLOSED = "admission_closed"
    CREDENTIAL_EXPOSURE = "credential_exposure"
    EVIDENCE_CAPACITY = "evidence_capacity"


@dataclass(frozen=True, slots=True)
class StepOutcome:
    end: StepEnd
    dispatches: tuple[DispatchId, ...]
    body: bytes | None = None
    record: DispatchRecord | None = None


class BudgetQueue:
    """Admit requests to shared budgets in arrival order.

    A shared budget is full while requests in flight hold their reservations.
    A request that can fit once they settle waits in its budget's queue
    instead of ending its turn. Every turn reads the round-start state and
    the world applies actions only after all turns end, so a wait changes
    when a model answers, not what it sees or does. One queue serves every
    model policy of a run.
    """

    # Seconds between checks of a waiting request, besides the wake-up after
    # each settled request; the check also notices a closed admission.
    RECHECK_SECONDS = 0.5

    def __init__(self) -> None:
        self._waiting: dict[str, deque[DispatchId]] = {}
        self._settled: dict[str, asyncio.Event] = {}

    async def reserve(
        self,
        journal: ProviderJournal,
        record: DispatchRecord,
        deadline: float,
        clock: Callable[[], float],
    ) -> DispatchRecord:
        """Reserve the request's largest charge, waiting while it is held.

        Raise `BudgetExhausted` when the budget cannot cover it, or when the
        deadline passes while it waits.
        """
        payer = record.payer_id
        if payer is None:
            return journal.reserve(record.dispatch_id)
        queue = self._waiting.setdefault(payer, deque())
        settled = self._settled.setdefault(payer, asyncio.Event())
        queue.append(record.dispatch_id)
        try:
            while True:
                if queue[0] == record.dispatch_id:
                    try:
                        return journal.reserve(record.dispatch_id)
                    except BudgetHeld:
                        pass
                remaining = deadline - clock()
                if remaining <= 0:
                    raise BudgetExhausted(
                        "The deadline passed while the budget was held."
                    )
                settled.clear()
                try:
                    await asyncio.wait_for(
                        settled.wait(), min(remaining, self.RECHECK_SECONDS)
                    )
                except TimeoutError:
                    pass
        finally:
            queue.remove(record.dispatch_id)
            # The next request in the queue may now go ahead.
            settled.set()

    def settle(self, record: DispatchRecord) -> None:
        """Wake the requests that wait on the budget of a settled request."""
        if record.payer_id is not None and record.payer_id in self._settled:
            self._settled[record.payer_id].set()


@dataclass(slots=True)
class StepSettings:
    """Hold the limits that the step executor applies to every step."""

    provider_retries: int = _DEFAULTS.provider_retries
    # Retries of a live model's first step when the response holds no output;
    # see `RunSettings.empty_response_retries`.
    empty_response_retries: int = _DEFAULTS.empty_response_retries
    # Retries of a response without a needed answer; see `RunSettings`.
    answer_retries: int = _DEFAULTS.answer_limit
    # Retries of a sent request whose outcome is unknown.
    unknown_retries: int = _DEFAULTS.unknown_retries
    # Shared by every policy that uses the same transport; see `RateController`.
    pacer: RateController = field(default_factory=RateController)
    # Shared by every model policy of a run; see `BudgetQueue`.
    budgets: BudgetQueue = field(default_factory=BudgetQueue)
    study_requests: StudyRequests | None = None
    sleep: Callable[[float], object] = asyncio.sleep
    clock: Callable[[], float] = monotonic


@dataclass(frozen=True, slots=True)
class StepContext:
    journal: ProviderJournal
    transport: ModelTransport
    account: ProviderAccount
    participant: ParticipantId
    view_id: ViewId
    round: int


def _retryable(record: DispatchRecord) -> bool:
    """Return True when an attempt provably reached no model generation."""
    if record.state is DispatchState.CANCELLED:
        return record.reason == "not_sent"
    if record.state is DispatchState.REJECTED:
        return record.http_status in RETRY_STATUSES
    if record.state is DispatchState.COUNT_FAILED:
        return record.reason not in {
            "input_limit",
            "restart",
            "count_unavailable",
        } and (
            record.count_status is None
            or record.count_status not in CONFIGURATION_STATUSES
        )
    return False


def _throttled(record: DispatchRecord, body: bytes | None = None) -> bool:
    """Return True when the provider asked for a slower pace.

    HTTP 429 asks so, and so does an HTTP 402 whose body asks to wait for
    requests in flight.
    """
    return record.state is DispatchState.REJECTED and (
        record.http_status == 429
        or (record.http_status == 402 and in_flight_wait(body))
    )


def _unpaid(record: DispatchRecord, body: bytes | None) -> bool:
    """Return True when the account cannot pay and waiting does not resolve it.

    That is an HTTP 402 answer, or an HTTP 403 answer whose body reports a
    used-up key limit.
    """
    return record.state is DispatchState.REJECTED and (
        record.http_status == 402 or (record.http_status == 403 and key_limit(body))
    )


def _restarted(record: DispatchRecord) -> bool:
    if record.state is DispatchState.CANCELLED and record.reason == "budget_paused":
        return True
    return record.reason == "restart" and record.state in {
        DispatchState.CANCELLED,
        DispatchState.COUNT_FAILED,
    }


def _backoff(attempt: int, response: TransportResponse | None) -> float:
    if response is not None and response.retry_after is not None:
        return min(response.retry_after, MAX_RETRY_AFTER_SECONDS)
    return min(float(2 ** min(attempt, 5)), MAX_BACKOFF_SECONDS)


type Unusable = Callable[[bytes], tuple[str, ...]]


async def run_step(
    context: StepContext,
    settings: StepSettings,
    step: int,
    request: bytes,
    *,
    deadline: float,
    turn_deadline: float,
    unusable: Unusable | None = None,
    resends: Mapping[str, int] | None = None,
) -> StepOutcome:
    """Return the response of one step, or the reason why it has none.

    `unusable` names, in order, the kinds of fault that make a complete
    response unusable for the caller, such as `"empty"` or `"answer"`. A
    response is sent again as a new attempt while one of its kinds has
    retries left in `resends`; the first such kind uses one. The last
    response is returned either way. The check depends only on the response
    bytes and the caller's retained turn, so a resumed run takes the same
    attempts as the original one.

    A complete response whose body reports that the provider failed is
    retried like a server error, within `provider_retries`. A sent request
    whose outcome is unknown is retried at most `unknown_retries` times.
    """
    try:
        # The check runs before the journal keeps any request bytes. A
        # credential in the input is not transient: every retry would hold it.
        context.transport.validate_request(request)
    except TransportFailure as failure:
        if failure.reason is not TransportFailureReason.CREDENTIAL_EXPOSURE:
            raise
        return StepOutcome(StepEnd.CREDENTIAL_EXPOSURE, ())
    digest = hashlib.sha256(request).hexdigest()
    retained = context.journal.attempts(context.participant, context.round, step)
    dispatches: list[DispatchId] = [record.dispatch_id for record in retained]
    # Retries after faults are bounded by `provider_retries`. Throttled
    # attempts are bounded by the turn deadline and the budget instead.
    retries = throttles = unknowns = 0
    used: dict[str, int] = {}
    limits = resends or {}
    known_count: int | None = None

    def accepted(body: bytes) -> bool:
        """Return whether a complete response ends the step's attempts."""
        nonlocal retries
        if retries < settings.provider_retries and reports_failure(body):
            retries += 1
            return False
        if unusable is None:
            return True
        for kind in unusable(body):
            if used.get(kind, 0) < limits.get(kind, 0):
                used[kind] = used.get(kind, 0) + 1
                return False
        return True

    for index, record in enumerate(retained):
        if record.request_digest != digest:
            raise ResumeUnavailable("A retained request differs from the rebuilt one.")
        if record.input_tokens is not None:
            known_count = record.input_tokens
        if record.state is DispatchState.COMPLETED:
            body = context.journal.response(record)
            if body is None or accepted(body):
                return StepOutcome(StepEnd.RESPONSE, tuple(dispatches), body, record)
            continue
        if record.state is DispatchState.UNKNOWN:
            if index + 1 < len(retained):
                # The turn retried this request while it ran.
                unknowns += 1
                continue
            # `resume_async` blocked before any turn ran unless the operator
            # chose to skip unknown requests.
            return StepOutcome(
                StepEnd.UNKNOWN_AT_RESUME, tuple(dispatches), None, record
            )
        body = context.journal.response(record)
        if _throttled(record, body) or _unpaid(record, body):
            # A run that suspended because the account could not pay sends
            # the request again.
            throttles += 1
        elif record.state is DispatchState.REJECTED and (
            record.http_status in CONFIGURATION_STATUSES
        ):
            return StepOutcome(StepEnd.CONFIGURATION, tuple(dispatches), None, record)
        elif _retryable(record):
            retries += 1
        elif not _restarted(record):
            return _failure(record, tuple(dispatches))
    attempt = len(retained)
    last_response: TransportResponse | None = None
    while True:
        if retries > settings.provider_retries:
            return StepOutcome(StepEnd.PROVIDER_ERROR, tuple(dispatches))
        if (retries or throttles) and attempt:
            pause = _backoff(retries + throttles - 1, last_response)
            if settings.clock() + pause >= min(deadline, turn_deadline):
                return StepOutcome(StepEnd.PROVIDER_ERROR, tuple(dispatches))
            await _sleep(settings, pause)
        if settings.clock() >= turn_deadline:
            return StepOutcome(StepEnd.TIME_LIMIT, tuple(dispatches))
        outcome, response = await _attempt(
            context,
            settings,
            step,
            attempt,
            request,
            known_count,
            deadline=deadline,
            turn_deadline=turn_deadline,
        )
        if outcome.record is not None:
            dispatches.append(outcome.record.dispatch_id)
            if outcome.record.input_tokens is not None:
                known_count = outcome.record.input_tokens
        last_response = response
        attempt += 1
        if (
            outcome.end is StepEnd.RESPONSE
            and outcome.body is not None
            and not accepted(outcome.body)
        ):
            continue
        if outcome.end is StepEnd.UNKNOWN and unknowns < settings.unknown_retries:
            # The request keeps its reservation; a new attempt asks again.
            unknowns += 1
            continue
        if outcome.end is not StepEnd.PROVIDER_ERROR or outcome.record is None:
            return StepOutcome(
                outcome.end, tuple(dispatches), outcome.body, outcome.record
            )
        if _throttled(outcome.record, None if response is None else response.body):
            throttles += 1
        elif _unpaid(outcome.record, None if response is None else response.body):
            if settings.study_requests is not None:
                settings.study_requests.stop(account=True)
            raise ProviderAccountUnavailable(
                "The provider account cannot pay for requests."
            )
        elif _retryable(outcome.record):
            retries += 1
        else:
            return _failure(outcome.record, tuple(dispatches))


async def _sleep(settings: StepSettings, seconds: float) -> None:
    result = settings.sleep(seconds)
    if asyncio.iscoroutine(result):
        await result


def _failure(record: DispatchRecord, dispatches: tuple[DispatchId, ...]) -> StepOutcome:
    if record.state is DispatchState.COUNT_FAILED and record.reason == "input_limit":
        return StepOutcome(StepEnd.INPUT_LIMIT, dispatches, None, record)
    if (
        record.state is DispatchState.COUNT_FAILED
        and record.count_status in CONFIGURATION_STATUSES
    ) or (
        record.state is DispatchState.REJECTED
        and record.http_status in CONFIGURATION_STATUSES
    ):
        return StepOutcome(StepEnd.CONFIGURATION, dispatches, None, record)
    if record.state is DispatchState.CANCELLED and record.reason == "budget":
        return StepOutcome(StepEnd.BUDGET, dispatches, None, record)
    return StepOutcome(StepEnd.PROVIDER_ERROR, dispatches, None, record)


async def _attempt(
    context: StepContext,
    settings: StepSettings,
    step: int,
    attempt: int,
    request: bytes,
    known_count: int | None,
    *,
    deadline: float,
    turn_deadline: float,
) -> tuple[StepOutcome, TransportResponse | None]:
    journal = context.journal
    try:
        record = journal.begin(
            context.participant,
            context.view_id,
            context.round,
            step,
            attempt,
            request,
            input_tokens=known_count,
        )
    except (
        AccountingCapacityExhausted,
        BudgetExhausted,
        InputLimit,
        ProviderAdmissionClosed,
    ) as exc:
        return _refused_admission(exc), None
    if record.state is DispatchState.COUNTING:
        try:
            async with settings.pacer.slot(
                deadline=min(deadline, turn_deadline), clock=settings.clock
            ):
                request_deadline = min(deadline, turn_deadline)
                if settings.clock() >= request_deadline:
                    record = journal.count_failed(record.dispatch_id, "deadline")
                    return StepOutcome(StepEnd.TIME_LIMIT, (), None, record), None
                try:
                    journal.check_count_admission(record.dispatch_id)
                except ProviderAdmissionClosed:
                    record = journal.count_failed(
                        record.dispatch_id, "admission_closed"
                    )
                    return StepOutcome(StepEnd.ADMISSION_CLOSED, (), None, record), None
                record, response = await _count(
                    context, record, request, request_deadline, settings.clock
                )
                if response is not None:
                    await settings.pacer.observe(
                        response.status_code, response.retry_after
                    )
        except PacingDeadlineExpired:
            record = journal.count_failed(record.dispatch_id, "deadline")
            return StepOutcome(StepEnd.TIME_LIMIT, (), None, record), None
        if record.state is DispatchState.COUNT_FAILED:
            return StepOutcome(StepEnd.PROVIDER_ERROR, (), None, record), response
    try:
        record = await settings.budgets.reserve(
            journal, record, min(deadline, turn_deadline), settings.clock
        )
    except (BudgetExhausted, ProviderAdmissionClosed) as exc:
        record = journal.cancel(record.dispatch_id, "budget")
        outcome = _refused_admission(exc)
        return StepOutcome(outcome.end, (), None, record), None
    reserved = record
    budget = settings.study_requests
    held = False
    completed: DispatchRecord | None = None
    try:
        if budget is not None:
            try:
                await budget.reserve(
                    record.reserved_cost_nanodollars,
                    min(deadline, turn_deadline) - settings.clock(),
                )
                held = True
            except TimeoutError as exc:
                raise PacingDeadlineExpired from exc
            except ProviderAccountUnavailable:
                journal.cancel(record.dispatch_id, "budget_paused")
                raise
        outcome, response = await _send(
            context, settings, record, request, deadline, turn_deadline
        )
        completed = outcome.record
        return outcome, response
    except RequestTooLarge:
        record = journal.cancel(record.dispatch_id, "token_rate_limit")
        return StepOutcome(StepEnd.INPUT_LIMIT, (), None, record), None
    except PacingDeadlineExpired:
        record = journal.cancel(record.dispatch_id, "deadline")
        return StepOutcome(StepEnd.TIME_LIMIT, (), None, record), None
    finally:
        # The request no longer holds its reservation in flight.
        settings.budgets.settle(reserved)
        if held and budget is not None:
            latest = completed or journal.get(reserved.dispatch_id) or reserved
            budget.settle(
                reserved.reserved_cost_nanodollars, usage_contribution(latest)[3]
            )


async def _send(
    context: StepContext,
    settings: StepSettings,
    record: DispatchRecord,
    request: bytes,
    deadline: float,
    turn_deadline: float,
) -> tuple[StepOutcome, TransportResponse | None]:
    """Send a reserved request and record its outcome."""
    journal = context.journal
    target = context.account.target
    batch = settings.study_requests
    queued_at = settings.clock() if batch else 0.0
    async with settings.pacer.slot(
        (record.input_tokens or 0) + record.reserved_output_tokens,
        deadline=min(deadline, turn_deadline),
        clock=settings.clock,
    ):
        if settings.clock() >= min(deadline, turn_deadline):
            record = journal.cancel(record.dispatch_id, "deadline")
            return StepOutcome(StepEnd.TIME_LIMIT, (), None, record), None
        if batch is not None:
            try:
                batch.check_dispatch()
            except ProviderAccountUnavailable:
                journal.cancel(record.dispatch_id, "budget_paused")
                raise
        try:
            journal.admit(record.dispatch_id, request)
        except ProviderAdmissionClosed:
            record = journal.cancel(record.dispatch_id, "admission_closed")
            return StepOutcome(StepEnd.ADMISSION_CLOSED, (), None, record), None
        sent_at = settings.clock()
        if batch is not None:
            batch.wait_seconds += sent_at - queued_at
            batch.in_flight += 1
            batch.peak = max(batch.peak, batch.in_flight)
            batch.started += 1
            batch.retries += int(record.attempt > 0)
        token = _outgoing.set(record)
        try:
            response = await context.transport.post_response(
                request,
                deadline=min(
                    deadline,
                    turn_deadline,
                    settings.clock() + target.timeout_seconds,
                ),
                max_response_bytes=target.max_response_bytes,
            )
        except TransportFailure as exc:
            if exc.reason is TransportFailureReason.BUDGET_PAUSED:
                journal.not_sent(record.dispatch_id, budget_paused=True)
                if batch is not None:
                    batch.stop()
                raise BudgetPaused(
                    "The local budget cannot cover the next request."
                ) from exc
            if exc.reason is TransportFailureReason.NOT_SENT:
                record = journal.not_sent(record.dispatch_id)
                return StepOutcome(StepEnd.PROVIDER_ERROR, (), None, record), None
            record = journal.unknown(
                record.dispatch_id,
                exc.reason.value,
                status_code=exc.status_code,
                request_id=exc.request_id,
                partial=exc.partial_body,
            )
            return StepOutcome(StepEnd.UNKNOWN, (), None, record), None
        except asyncio.CancelledError:
            journal.unknown(record.dispatch_id, "cancelled")
            raise
        finally:
            _outgoing.reset(token)
            if batch is not None:
                batch.in_flight -= 1
        await settings.pacer.observe(response.status_code, response.retry_after)
    if response.source != context.account.source and context.account.source != "manual":
        record = journal.unknown(record.dispatch_id, "source_mismatch")
        return StepOutcome(StepEnd.UNKNOWN, (), None, record), response
    usage: ProviderUsage | None = None
    if response.status_code == 200:
        try:
            usage = response_usage(response.body, target)
        except ProtocolError:
            usage = None
    record = journal.complete(
        record.dispatch_id,
        response.body,
        status_code=response.status_code,
        request_id=response.request_id,
        usage=usage,
        duration_ms=max(0.0, (settings.clock() - sent_at) * 1000),
    )
    if record.state is DispatchState.COMPLETED:
        return StepOutcome(StepEnd.RESPONSE, (), response.body, record), response
    return StepOutcome(StepEnd.PROVIDER_ERROR, (), None, record), response


def _refused_admission(exc: ProviderUnavailable) -> StepOutcome:
    if isinstance(exc, AccountingCapacityExhausted):
        return StepOutcome(StepEnd.EVIDENCE_CAPACITY, ())
    if isinstance(exc, BudgetExhausted):
        return StepOutcome(StepEnd.BUDGET, ())
    if isinstance(exc, InputLimit):
        return StepOutcome(StepEnd.INPUT_LIMIT, ())
    if isinstance(exc, ProviderAdmissionClosed):
        return StepOutcome(StepEnd.ADMISSION_CLOSED, ())
    raise exc


async def _count(
    context: StepContext,
    record: DispatchRecord,
    request: bytes,
    deadline: float,
    clock: Callable[[], float],
) -> tuple[DispatchRecord, TransportResponse | None]:
    journal = context.journal
    target = context.account.target
    transport = context.transport
    if isinstance(target, OpenRouterTarget) or not isinstance(
        transport, CountTransport
    ):
        record = journal.count_failed(record.dispatch_id, "count_unavailable")
        return record, None
    try:
        response = await transport.post_count(
            token_count_body(request),
            deadline=min(deadline, clock() + target.timeout_seconds),
            max_response_bytes=4096,
        )
    except TransportFailure as exc:
        return journal.count_failed(record.dispatch_id, exc.reason.value), None
    except asyncio.CancelledError:
        journal.count_failed(record.dispatch_id, "cancelled")
        raise
    return (
        journal.counted(
            record.dispatch_id, response.body, status_code=response.status_code
        ),
        response,
    )
