"""Encode Responses API requests and parse responses offline.

The request is stateless: the platform sends the whole input each time and
asks for encrypted reasoning so that the model keeps its reasoning between the
steps of a turn. Parsing never raises for model mistakes inside a valid
response. It raises `ProtocolError` for a response that breaks the schema.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from pydantic import ValidationError

from mase import openrouter_protocol
from mase.encoding import InvalidJSON, JsonValue, canonical_bytes, parse_json
from mase.provider_errors import ProtocolCode, http_error
from mase.provider_errors import ProtocolError as ProtocolError
from mase.provider_types import (
    ActualUsage,
    OpenRouterTarget,
    ProviderTarget,
    ProviderUsage,
)
from mase.schemas import ParticipantSpec


def validate_builtin_policy_identity(
    participant: ParticipantSpec,
    target: ProviderTarget | str,
    *,
    controlled_text: bool | None = None,
) -> bool:
    """Check a built-in policy label against its kind and provider target.

    Return False for a custom policy label.
    """
    ordinary = {"openai.responses", "openrouter.responses"}
    controlled = {"openai.controlled_text", "openrouter.controlled_text"}
    if participant.policy_id not in ordinary | controlled:
        return False
    expected_kind = (
        controlled_text
        if controlled_text is not None
        else participant.policy_id in controlled
    )
    provider = target if isinstance(target, str) else target.provider
    expected_id = (
        f"{provider}.controlled_text" if expected_kind else f"{provider}.responses"
    )
    if participant.policy_id != expected_id:
        raise ProtocolError("Built-in policy label differs from its provider target")
    return True


class ResponseStatus(StrEnum):
    COMPLETED = "completed"
    INCOMPLETE = "incomplete"
    FAILED = "failed"
    CANCELLED = "cancelled"
    IN_PROGRESS = "in_progress"
    QUEUED = "queued"


@dataclass(frozen=True, slots=True)
class FunctionCall:
    call_id: str
    name: str
    arguments: str
    finished: bool


@dataclass(frozen=True, slots=True)
class ParsedResponse:
    """Hold the parts of a response that the turn loop uses.

    `kept` holds the output items that go back to the model in later
    requests: every finished item, in order.
    """

    status: ResponseStatus
    kept: tuple[dict[str, JsonValue], ...]
    calls: tuple[FunctionCall, ...]
    text: str

    def final_text(self) -> str:
        """Select one complete answer for a structured-output consumer."""
        if self.status is not ResponseStatus.COMPLETED or self.calls:
            raise ProtocolError("A structured answer must complete without tool calls")
        messages = [item for item in self.kept if item["type"] == "message"]
        phased = any(item.get("phase") is not None for item in messages)
        answers = (
            [item for item in messages if item.get("phase") == "final_answer"]
            if phased
            else messages
        )
        if len(answers) != 1:
            raise ProtocolError("A structured response must contain one final answer")
        parts: list[str] = []
        for raw in _array(answers[0]["content"]):
            content = _object(raw)
            if content["type"] != "output_text":
                raise ProtocolError(
                    "A structured answer contains a refusal",
                    code=ProtocolCode.PROVIDER_REFUSAL,
                    path="/output",
                )
            parts.append(_text(content["text"]))
        result = "".join(parts)
        if not result:
            raise ProtocolError("A structured answer is empty")
        return result


def _object(value: JsonValue) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise ProtocolError("Protocol value must be a JSON object")
    return value


def _array(value: JsonValue) -> list[JsonValue]:
    if not isinstance(value, list):
        raise ProtocolError("Protocol value must be a JSON array")
    return value


def _text(value: JsonValue) -> str:
    if not isinstance(value, str):
        raise ProtocolError("Protocol text must be a string")
    return value


def _identifier(value: JsonValue) -> str:
    identifier = _text(value)
    if not 1 <= len(identifier) <= 256 or any(
        not char.isprintable() or char.isspace() for char in identifier
    ):
        raise ProtocolError(
            "Provider identifier contains unsupported characters",
            code=ProtocolCode.PROVIDER_ID,
        )
    return identifier


def _fields(item: dict[str, JsonValue], allowed: set[str], required: set[str]) -> None:
    if set(item) - allowed or not required <= set(item):
        raise ProtocolError("Protocol item has unsupported or missing fields")


def _finished(item: dict[str, JsonValue]) -> bool:
    return item.get("status") in (None, "completed")


def _check_item(item: dict[str, JsonValue], target: ProviderTarget) -> None:
    kind = item.get("type")
    if "id" in item:
        try:
            _identifier(item["id"])
        except ProtocolError as exc:
            raise ProtocolError(
                "Provider output identifier is invalid",
                code=ProtocolCode.PROVIDER_ID,
                path="/id",
            ) from exc
    if item.get("status") not in (None, "completed", "in_progress", "incomplete"):
        raise ProtocolError("Provider output item status is invalid")
    if kind == "function_call":
        _fields(
            item,
            {"type", "id", "call_id", "name", "arguments", "status"},
            {"type", "call_id", "name", "arguments"},
        )
        try:
            _identifier(item["call_id"])
        except ProtocolError as exc:
            raise ProtocolError(
                "Provider call identifier is invalid",
                code=ProtocolCode.PROVIDER_ID,
                path="/call_id",
            ) from exc
        _text(item["name"])
        _text(item["arguments"])
    elif kind == "message":
        _fields(
            item,
            {"type", "id", "role", "content", "status", "phase"},
            {"type", "role", "content"},
        )
        if item["role"] != "assistant":
            raise ProtocolError("Provider output messages must use the assistant role")
        if item.get("phase") not in (None, "commentary", "final_answer"):
            raise ProtocolError("Provider message phase is unsupported")
        for raw in _array(item["content"]):
            content = _object(raw)
            if content.get("type") == "output_text":
                _fields(
                    content,
                    {"type", "text", "annotations", "logprobs"},
                    {"type", "text"},
                )
                _text(content["text"])
            elif content.get("type") == "refusal":
                _fields(content, {"type", "refusal"}, {"type", "refusal"})
                _text(content["refusal"])
            else:
                raise ProtocolError("Provider message content type is unsupported")
    elif kind == "reasoning":
        _fields(
            item,
            {"type", "id", "summary", "content", "encrypted_content", "status"}
            | (
                {"format", "signature"}
                if isinstance(target, OpenRouterTarget)
                else set()
            ),
            {"type", "summary"},
        )
        # OpenRouter can attach an opaque provider signature. Keep it with
        # the item for subsequent calls within this turn.
        if "signature" in item:
            _text(item["signature"])
        for raw in _array(item["summary"]):
            summary = _object(raw)
            _fields(summary, {"type", "text"}, {"type", "text"})
    else:
        raise ProtocolError(
            "Provider output item type is unsupported", code=ProtocolCode.OUTPUT_ITEM
        )


def _message_text(item: dict[str, JsonValue]) -> str:
    parts: list[str] = []
    for raw in _array(item.get("content", [])):
        content = _object(raw)
        value = content.get("text", content.get("refusal"))
        if isinstance(value, str):
            parts.append(value)
    return "".join(parts)


def reports_failure(raw: bytes) -> bool:
    """Return whether a complete HTTP 200 body reports that the provider failed.

    Such a body holds an `error` object or the status `failed` or
    `cancelled`. The model's output, if any, is not usable.
    """
    try:
        body = parse_json(raw)
    except InvalidJSON:
        return False
    return isinstance(body, dict) and (
        body.get("error") is not None or body.get("status") in {"failed", "cancelled"}
    )


def parse_response(raw: bytes, target: ProviderTarget) -> ParsedResponse:
    """Parse a complete HTTP 200 response body."""
    try:
        body = _object(parse_json(raw, max_bytes=target.max_response_bytes))
    except InvalidJSON as exc:
        raise ProtocolError(
            "Provider response is not valid JSON", code=ProtocolCode.RESPONSE_JSON
        ) from exc
    if body.get("error") is not None:
        raise http_error(raw)
    if isinstance(target, OpenRouterTarget):
        openrouter_protocol.validate_routing(body, target)
    try:
        status = ResponseStatus(_text(body.get("status")))
    except ValueError as exc:
        raise ProtocolError(
            "Provider response status is invalid",
            code=ProtocolCode.RESPONSE_STATUS,
            path="/status",
        ) from exc
    if body.get("model") != target.model:
        raise ProtocolError(
            "Provider response identifies a different model",
            code=ProtocolCode.RESPONSE_MODEL,
            path="/model",
        )
    if status not in {ResponseStatus.COMPLETED, ResponseStatus.INCOMPLETE}:
        raise ProtocolError(
            "Provider response did not finish",
            code=ProtocolCode.RESPONSE_STATUS,
            path="/status",
        )
    kept: list[dict[str, JsonValue]] = []
    calls: list[FunctionCall] = []
    seen: set[str] = set()
    text: list[str] = []
    for index, raw_item in enumerate(_array(body.get("output"))):
        item = _object(raw_item)
        try:
            _check_item(item, target)
        except ProtocolError as exc:
            raise ProtocolError(
                str(exc), code=exc.code, path=f"/output/{index}{exc.path}"
            ) from exc
        finished = _finished(item)
        if item["type"] == "function_call":
            call_id = _identifier(item["call_id"])
            if call_id in seen:
                raise ProtocolError(
                    "Provider call identifiers must be unique",
                    code=ProtocolCode.DUPLICATE_CALL,
                    path=f"/output/{index}/call_id",
                )
            seen.add(call_id)
            calls.append(
                FunctionCall(
                    call_id, _text(item["name"]), _text(item["arguments"]), finished
                )
            )
        elif item["type"] == "message" and finished:
            text.append(_message_text(item))
        if finished:
            kept.append(item)
    return ParsedResponse(status, tuple(kept), tuple(calls), "\n".join(text))


def _usage(value: JsonValue) -> ProviderUsage | None:
    if value is None:
        return None
    raw = _object(value)
    inputs = raw.get("input_tokens_details")
    outputs = raw.get("output_tokens_details")
    input_details = _object(inputs) if inputs is not None else {}
    output_details = _object(outputs) if outputs is not None else {}
    usage = ActualUsage.model_validate(
        {
            "input_tokens": raw.get("input_tokens"),
            "output_tokens": raw.get("output_tokens"),
            "cache_read_tokens": input_details.get("cached_tokens"),
            "cache_write_tokens": input_details.get("cache_write_tokens"),
            "reasoning_tokens": output_details.get("reasoning_tokens"),
        }
    )
    total = raw.get("total_tokens")
    if total is not None and total != usage.input_tokens + usage.output_tokens:
        raise ProtocolError("Provider total token count is inconsistent")
    return usage


def response_usage(raw: bytes, target: ProviderTarget) -> ProviderUsage | None:
    """Read usage from a response body, independently of its output."""
    try:
        body = _object(parse_json(raw, max_bytes=target.max_response_bytes))
        if body.get("model") != target.model:
            raise ProtocolError("Usage does not identify the selected model")
        if isinstance(target, OpenRouterTarget):
            return openrouter_protocol.response_usage(body, raw_response=raw)
        return _usage(body.get("usage"))
    except (InvalidJSON, ValidationError, ValueError) as exc:
        raise ProtocolError("Provider usage violates the declared schema") from exc


def user_item(text: str) -> dict[str, JsonValue]:
    return {"role": "user", "content": text}


def call_output(call_id: str, output: str) -> dict[str, JsonValue]:
    return {"type": "function_call_output", "call_id": call_id, "output": output}


def build_request(
    target: ProviderTarget,
    instructions: str,
    tools: Sequence[JsonValue],
    inputs: Sequence[JsonValue],
) -> bytes:
    """Return the canonical bytes of one stateless Responses request."""
    request: dict[str, JsonValue] = {
        **(
            openrouter_protocol.request_options(target)
            if isinstance(target, OpenRouterTarget)
            else {}
        ),
        "model": target.model,
        "instructions": instructions,
        "input": list(inputs),
        "reasoning": {"effort": target.reasoning_effort},
        "service_tier": target.service_tier,
        **(
            {}
            if isinstance(target, OpenRouterTarget)
            else {"parallel_tool_calls": True}
        ),
        "store": False,
        "background": False,
        "max_output_tokens": target.max_output_tokens,
        "truncation": "disabled",
        "include": ["reasoning.encrypted_content"],
    }
    if tools:
        request["tools"] = list(tools)
    return canonical_bytes(request)


def token_count_body(request: bytes) -> bytes:
    """Project the documented counting fields without changing their values."""
    body = _object(parse_json(request, max_bytes=len(request) + 1))
    allowed = {
        "model",
        "input",
        "instructions",
        "parallel_tool_calls",
        "reasoning",
        "text",
        "tool_choice",
        "tools",
        "truncation",
    }
    return canonical_bytes(
        {key: value for key, value in body.items() if key in allowed}
    )
