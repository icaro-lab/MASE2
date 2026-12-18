"""Send bounded HTTPS requests to declared Responses endpoints."""

import asyncio
import math
import re
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from enum import StrEnum
from time import monotonic
from types import TracebackType
from typing import ClassVar, Literal, Self

import httpx

from mase.encoding import InvalidJSON, parse_json
from mase.request_pool import RequestPool
from mase.run_settings import MAX_RETRY_AFTER_SECONDS

type TransportSource = Literal["network", "fixture"]

_ORIGIN = "https://api.openai.com"
_COUNT_PATH = "/v1/responses/input_tokens"
_RESPONSE_PATH = "/v1/responses"
_MAX_REQUEST_BYTES = 4 * 1024 * 1024
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_CLOSE_SECONDS = 5.0


class TransportFailureReason(StrEnum):
    # The connection failed before any request byte left. Nothing was sent.
    NOT_SENT = "not_sent"
    # A local spending limit withheld the entire request before any byte left.
    BUDGET_PAUSED = "budget_paused"
    INVALID_REQUEST = "invalid_request"
    TIMEOUT = "timeout"
    NETWORK = "network"
    RESPONSE_TOO_LARGE = "response_too_large"
    UNSUPPORTED_ENCODING = "unsupported_encoding"
    CREDENTIAL_EXPOSURE = "credential_exposure"


@dataclass(frozen=True, slots=True)
class TransportResponse:
    body: bytes = field(repr=False)
    status_code: int
    request_id: str | None
    source: TransportSource
    # Seconds from a numeric Retry-After header, when present.
    retry_after: float | None = None


class TransportFailure(RuntimeError):
    """Save the available response bytes up to the configured size limit."""

    def __init__(
        self,
        reason: TransportFailureReason,
        *,
        source: TransportSource,
        partial_body: bytes = b"",
        status_code: int | None = None,
        request_id: str | None = None,
    ) -> None:
        self.reason = reason
        self.source = source
        self.partial_body = partial_body
        self.status_code = status_code
        self.request_id = request_id
        super().__init__(f"Provider transport failed: {reason.value}.")


def _credential_bytes(value: object) -> bytes:
    if (
        not isinstance(value, str)
        or re.fullmatch(r"[A-Za-z0-9._~+/=-]{1,8192}", value) is None
    ):
        raise ValueError("Provider credential is not a valid bounded header value.")
    return value.encode("ascii")


def _fixture(value: object) -> httpx.MockTransport | None:
    if value is None or isinstance(value, httpx.MockTransport):
        return value
    raise ValueError("Fixture transport must use HTTPX MockTransport.")


async def _raw_chunks(response: httpx.Response) -> AsyncIterator[bytes]:
    # Mock responses can already hold bytes; network responses retain an open stream.
    if response.is_stream_consumed:
        yield response.content
        return
    if not isinstance(response.stream, httpx.AsyncByteStream):
        raise RuntimeError("Provider response requires an asynchronous byte stream.")
    async for chunk in response.stream:
        yield chunk


def _retry_after(value: str | None) -> float | None:
    if value is None or re.fullmatch(r"[0-9]{1,4}(\.[0-9]{1,3})?", value) is None:
        return None
    return float(value)


class _ResponsesTransport:
    """Own one HTTP client and an explicit credential without environment lookup."""

    __slots__ = (
        "_cleanup_failures",
        "_client",
        "_credential",
        "_mase_gate",
        "_request_pool",
        "_source",
    )
    _origin = _ORIGIN
    _response_path = _RESPONSE_PATH
    _count_path: str | None = _COUNT_PATH
    _headers: ClassVar[dict[str, str]] = {}
    _request_id_headers = ("x-request-id",)
    provider = "openai"

    def __init__(
        self,
        credential: str,
        *,
        fixture_transport: httpx.MockTransport | None = None,
        request_pool: RequestPool | None = None,
    ) -> None:
        self._request_pool = request_pool
        self._cleanup_failures = 0
        fixture_transport = _fixture(fixture_transport)
        # A fixture transport may run without a credential. Then no byte
        # pattern is guarded, and participant text cannot match one by chance.
        self._credential = (
            b""
            if credential == "" and fixture_transport is not None
            else _credential_bytes(credential)
        )
        self._source: TransportSource = (
            "fixture" if fixture_transport is not None else "network"
        )
        transport = (
            fixture_transport
            if fixture_transport is not None
            else httpx.AsyncHTTPTransport(
                retries=0,
                trust_env=False,
                # The pacer bounds requests in flight. The HTTP pool must not
                # add a hidden cap, so every model turn of a round can run.
                limits=httpx.Limits(
                    max_connections=None, max_keepalive_connections=512
                ),
            )
        )
        self._client = httpx.AsyncClient(
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            timeout=None,
            headers={"Accept": "application/json", "Accept-Encoding": "identity"},
        )

    @property
    def request_pool(self) -> RequestPool | None:
        return self._request_pool

    @property
    def response_cleanup_failures(self) -> int:
        """Complete responses retained after a separate stream cleanup failure."""
        return self._cleanup_failures

    def __repr__(self) -> str:
        return f"{type(self).__name__}(source={self._source!r})"

    @property
    def source(self) -> TransportSource:
        return self._source

    async def __aenter__(self) -> Self:
        await self._client.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        try:
            await self.aclose()
        except TransportFailure:
            if exc is None:
                raise
            exc.add_note("Provider client cleanup failed.")

    async def aclose(self) -> None:
        failure: TransportFailure | None = None
        try:
            async with asyncio.timeout(_CLOSE_SECONDS):
                await self._client.aclose()
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            failure = TransportFailure(
                TransportFailureReason.NOT_SENT, source=self._source
            )
        except (TimeoutError, httpx.TimeoutException):
            failure = TransportFailure(
                TransportFailureReason.TIMEOUT, source=self._source
            )
        except (httpx.RequestError, OSError):
            failure = TransportFailure(
                TransportFailureReason.NETWORK, source=self._source
            )
        finally:
            self._credential = b""
        if failure is not None:
            raise failure

    def validate_request(self, body: bytes) -> None:
        """Check generation bytes and credentials before durable request retention."""
        if self._client.is_closed:
            raise TransportFailure(
                TransportFailureReason.INVALID_REQUEST, source=self._source
            )
        self._validate_request(self._response_path, body)

    async def post_response(
        self, body: bytes, *, deadline: float, max_response_bytes: int
    ) -> TransportResponse:
        return await self._post(
            self._response_path,
            body,
            deadline=deadline,
            max_response_bytes=max_response_bytes,
        )

    def _validate_request(self, path: str, body: bytes) -> None:
        if self._credential and self._credential in body:
            raise TransportFailure(
                TransportFailureReason.CREDENTIAL_EXPOSURE, source=self._source
            )
        invalid = False
        try:
            payload = parse_json(body, max_bytes=_MAX_REQUEST_BYTES)
        except InvalidJSON:
            invalid = True
            payload = None
        if invalid or not isinstance(payload, dict):
            raise TransportFailure(
                TransportFailureReason.INVALID_REQUEST, source=self._source
            )
        if (
            "previous_response_id" in payload
            or "conversation" in payload
            or "prompt" in payload
        ):
            raise TransportFailure(
                TransportFailureReason.INVALID_REQUEST, source=self._source
            )
        if (
            payload.get("stream", False) is not False
            or payload.get("background", False) is not False
        ):
            raise TransportFailure(
                TransportFailureReason.INVALID_REQUEST, source=self._source
            )
        if path == self._response_path and payload.get("store") is not False:
            raise TransportFailure(
                TransportFailureReason.INVALID_REQUEST, source=self._source
            )
        if "tools" in payload:
            tools = payload["tools"]
            if not isinstance(tools, list) or any(
                not isinstance(tool, dict) or tool.get("type") != "function"
                for tool in tools
            ):
                raise TransportFailure(
                    TransportFailureReason.INVALID_REQUEST, source=self._source
                )

    def _request_id(self, response: httpx.Response, credential: bytes) -> str | None:
        for header in self._request_id_headers:
            value = response.headers.get(header)
            if value is None or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) is None:
                continue
            if credential and credential in value.encode("ascii"):
                continue
            return value
        return None

    async def _post(
        self, path: str, body: bytes, *, deadline: float, max_response_bytes: int
    ) -> TransportResponse:
        if path not in {self._count_path, self._response_path}:
            raise ValueError("Provider endpoint is unavailable.")
        if isinstance(deadline, bool) or not math.isfinite(deadline):
            raise ValueError("Provider deadline must be a finite monotonic time.")
        if (
            type(max_response_bytes) is not int
            or not 1 <= max_response_bytes <= _MAX_RESPONSE_BYTES
        ):
            raise ValueError(
                "Provider response limit must be a positive bounded integer."
            )
        if self._client.is_closed:
            raise TransportFailure(
                TransportFailureReason.INVALID_REQUEST, source=self._source
            )
        self._validate_request(path, body)
        credential = self._credential
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TransportFailure(TransportFailureReason.TIMEOUT, source=self._source)
        collected = bytearray()
        retry_after: float | None = None
        status_code: int | None = None
        request_id: str | None = None
        failure: TransportFailure | None = None
        try:
            async with asyncio.timeout(remaining):
                request = self._client.build_request(
                    "POST",
                    self._origin + path,
                    content=body,
                    headers={
                        **self._headers,
                        **(
                            {"Authorization": "Bearer " + credential.decode("ascii")}
                            if credential
                            else {}
                        ),
                        "Content-Type": "application/json",
                    },
                )
                request.headers.pop("cookie", None)
                response = await self._client.send(request, stream=True)
                exhausted = False
                try:
                    status_code = response.status_code
                    request_id = self._request_id(response, credential)
                    retry_after = _retry_after(response.headers.get("retry-after"))
                    if (
                        response.headers.get("content-encoding", "identity").lower()
                        != "identity"
                    ):
                        raise TransportFailure(
                            TransportFailureReason.UNSUPPORTED_ENCODING,
                            source=self._source,
                            status_code=status_code,
                            request_id=request_id,
                        )
                    async for chunk in _raw_chunks(response):
                        if (
                            credential
                            and credential
                            in bytes(collected[-len(credential) :]) + chunk
                        ):
                            collected.clear()
                            raise TransportFailure(
                                TransportFailureReason.CREDENTIAL_EXPOSURE,
                                source=self._source,
                                status_code=status_code,
                                request_id=request_id,
                            )
                        available = max_response_bytes - len(collected)
                        collected.extend(chunk[:available])
                        if len(chunk) > available:
                            raise TransportFailure(
                                TransportFailureReason.RESPONSE_TOO_LARGE,
                                source=self._source,
                                partial_body=bytes(collected),
                                status_code=status_code,
                                request_id=request_id,
                            )
                    exhausted = True
                finally:
                    pending = sys.exception()
                    try:
                        async with asyncio.timeout(
                            max(0.0, min(_CLOSE_SECONDS, deadline - monotonic()))
                        ):
                            await response.aclose()
                    except (TimeoutError, httpx.RequestError, OSError):
                        if exhausted and monotonic() < deadline:
                            # EOF was reached and the request is still in time.
                            # Only the shorter connection cleanup failed. Keep
                            # the exact body for normal parsing and accounting.
                            self._cleanup_failures += 1
                        elif pending is not None and not exhausted:
                            pending.add_note("Provider response cleanup failed.")
                        else:
                            raise
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            failure = TransportFailure(
                TransportFailureReason.NOT_SENT, source=self._source
            )
        except (TimeoutError, httpx.TimeoutException):
            failure = TransportFailure(
                TransportFailureReason.TIMEOUT,
                source=self._source,
                partial_body=bytes(collected),
                status_code=status_code,
                request_id=request_id,
            )
        except (httpx.RequestError, OSError):
            # HTTPX does not wrap every socket failure; an SSL read error can
            # arrive as a plain OSError. Both mean the network failed.
            failure = TransportFailure(
                TransportFailureReason.NETWORK,
                source=self._source,
                partial_body=bytes(collected),
                status_code=status_code,
                request_id=request_id,
            )
        # Raise outside the handler so HTTPX's request and authorization stay private.
        if failure is not None:
            raise failure
        if status_code is None:
            raise RuntimeError("Provider transport returned no HTTP status.")
        raw = bytes(collected)
        if (
            self.request_pool is not None
            and status_code == 429
            and self.provider == "openrouter"
        ):
            try:
                payload = parse_json(raw, max_bytes=max_response_bytes)
            except InvalidJSON:
                payload = None
            error = payload.get("error") if isinstance(payload, dict) else None
            meta = error.get("metadata") if isinstance(error, dict) else None
            if (
                isinstance(meta, dict)
                and meta.get("limit_source") == "openrouter_admission_control"
            ):
                self.request_pool.throttle(
                    1.0
                    if retry_after is None
                    else min(MAX_RETRY_AFTER_SECONDS, retry_after)
                )
        return TransportResponse(
            raw, status_code, request_id, self._source, retry_after
        )


class OpenAITransport(_ResponsesTransport):
    """Send bounded native OpenAI Responses and token-count requests."""

    async def post_count(
        self, body: bytes, *, deadline: float, max_response_bytes: int
    ) -> TransportResponse:
        return await self._post(
            _COUNT_PATH,
            body,
            deadline=deadline,
            max_response_bytes=max_response_bytes,
        )


class OpenRouterTransport(_ResponsesTransport):
    """Send Responses requests with one explicit OpenRouter credential."""

    _origin = "https://openrouter.ai"
    _response_path = "/api/v1/responses"
    _count_path = None
    _headers: ClassVar[dict[str, str]] = {"X-OpenRouter-Metadata": "enabled"}
    _request_id_headers = ("x-generation-id", "x-request-id")
    provider = "openrouter"
