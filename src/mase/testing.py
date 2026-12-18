"""Supply model replies offline with Python functions.

A fixture script receives one `FixtureTurn` for each model request and
returns the tool calls of that step. An empty list ends the turn with a
short text reply. `fixture_transport` turns the script into an
`OpenAITransport` with `source="fixture"`: it answers token-count and
generation requests, builds call IDs, and reports usage equal to the count.
For a controlled participant, a writer function supplies the text of each
planned message from its brief, as the model sees it; by default the text is
the message's intent. In a world that sets `view.words`, give the fixture
the same words, so that it finds the participant name and the round.

The script runs inside the run process. No request leaves it.
"""

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from math import ceil
from typing import Any, cast

import httpx

from mase.agents.controlled_protocol import MessageBrief, retained_briefs
from mase.agents.requests import current_turn
from mase.encoding import JsonValue, canonical_bytes, parse_json
from mase.openrouter_protocol import catalog_rates
from mase.provider_protocol import token_count_body
from mase.provider_types import OpenRouterTarget
from mase.transport import OpenAITransport, OpenRouterTransport
from mase.view.words import ViewWord

# Synthetic token counts use about four bytes per token. They test
# accounting rules; they do not estimate a provider bill.
_BYTES_PER_TOKEN = 4


@dataclass(frozen=True, slots=True)
class ToolCall:
    """Hold one tool call that a fixture script returns."""

    tool: str
    arguments: Mapping[str, Any] = field(default_factory=dict[str, Any])


def tool_call(tool: str, /, **arguments: Any) -> ToolCall:
    """Return a call of `tool` with the arguments a model would send.

    A custom action takes its declared arguments beside `target` and
    `expected_version`, as its tool schema shows.
    """
    return ToolCall(tool, arguments)


@dataclass(frozen=True, slots=True)
class FixtureTurn:
    """Describe one model request to a fixture script.

    `participant` is the display name and `view` is the decoded current
    update of the turn. `round` is None when the world hides round numbers
    (`view.show_rounds=False`). `step` counts the earlier requests of the
    turn. `outputs` holds the decoded answers to the calls of the previous
    step, in call order. `tools` names the offered tools, as the model sees
    them.
    """

    participant: str
    round: int | None
    step: int
    view: dict[str, JsonValue]
    tools: tuple[str, ...]
    outputs: tuple[JsonValue, ...]


type FixtureScript = Callable[[FixtureTurn], Sequence[ToolCall]]
type FixtureWriter = Callable[[FixtureTurn, MessageBrief], str]


def _intent(turn: FixtureTurn, message: MessageBrief) -> str:
    return message.intent


def _writing(body: dict[str, JsonValue]) -> bool:
    """Return whether a request asks a controlled participant for its texts."""
    text = body.get("text")
    form = text.get("format") if isinstance(text, dict) else None
    return isinstance(form, dict) and (
        form.get("name") == "controlled_text" or form.get("type") == "json_object"
    )


def _tokens(content: bytes) -> int:
    return max(1, ceil(len(token_count_body(content)) / _BYTES_PER_TOKEN))


def _turn(body: dict[str, JsonValue], words: Mapping[ViewWord, str]) -> FixtureTurn:
    items = body.get("input")
    if not isinstance(items, list):
        raise ValueError("The fixture request has no input list.")
    current = current_turn(items)
    view = parse_json(current.text, max_bytes=len(current.text.encode()) + 1)
    if not isinstance(view, dict):
        raise ValueError("The fixture request holds no participant view.")
    you = view.get(words.get("you", "you"))
    number = view.get(words.get("round", "round"))
    if not isinstance(you, dict) or (number is not None and type(number) is not int):
        raise ValueError("The fixture request holds no participant view.")
    tools = body.get("tools", [])
    return FixtureTurn(
        participant=str(you.get(words.get("name", "name"))),
        round=number if type(number) is int else None,
        step=len(current.outputs),
        view=view,
        tools=tuple(
            str(tool.get("name")) for tool in _list(tools) if isinstance(tool, dict)
        ),
        outputs=tuple(
            parse_json(text, max_bytes=len(text.encode()) + 1)
            for _, text in (current.outputs[-1] if current.outputs else ())
        ),
    )


def _list(value: JsonValue) -> list[JsonValue]:
    return value if isinstance(value, list) else []


def _prefix(turn: FixtureTurn, body: dict[str, JsonValue]) -> str:
    """Return a prefix that makes the IDs of a step unique within the request.

    Without a round number, the count of updates in the input takes its place.
    """
    if turn.round is not None:
        return f"{turn.round}_{turn.step}"
    items = body.get("input")
    updates = sum(
        isinstance(item, dict) and item.get("role") == "user" for item in _list(items)
    )
    return f"t{updates}_{turn.step}"


def _message(prefix: str, text: str) -> list[JsonValue]:
    return [
        {
            "type": "message",
            "id": f"msg_{prefix}",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }
    ]


def _output(prefix: str, calls: Sequence[ToolCall]) -> list[JsonValue]:
    if not calls:
        return _message(prefix, "Done.")
    return [
        {
            "type": "function_call",
            "id": f"fc_{prefix}_{index}",
            # The round, or the count of updates, and the step make each call
            # ID unique within a turn.
            "call_id": f"call_{prefix}_{index}",
            "name": call.tool,
            "arguments": json.dumps(dict(call.arguments)),
            "status": "completed",
        }
        for index, call in enumerate(calls)
    ]


def fixture_handler(
    script: FixtureScript,
    write: FixtureWriter = _intent,
    *,
    openrouter: OpenRouterTarget | None = None,
    words: Mapping[ViewWord, str] | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    """Return the HTTPX handler that answers requests with `script`.

    `write` gives the text of each message that a controlled participant's
    plan asks for. Wrap the handler to test provider faults: return an error
    response for some requests and pass the others to this handler. With
    `openrouter`, each response also carries the routing evidence of that
    target and a charge at its catalog rates, as OpenRouter reports them.
    `words` is the `view.words` of the world.
    """
    shown = dict(words or {})

    def handle(request: httpx.Request) -> httpx.Response:
        content = request.content
        tokens = _tokens(content)
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(
                200, json={"object": "response.input_tokens", "input_tokens": tokens}
            )
        body = parse_json(content, max_bytes=len(content) + 1)
        if not isinstance(body, dict):
            raise ValueError("The fixture request is not a JSON object.")
        turn = _turn(body, shown)
        prefix = _prefix(turn, body)
        if _writing(body):
            texts: list[JsonValue] = [
                {"label": message.label, "text": write(turn, message)}
                for message in retained_briefs(str(body.get("instructions")))
            ]
            output = _message(prefix, json.dumps({"messages": texts}))
        else:
            returned = cast(Sequence[object], script(turn))
            calls = [call for call in returned if isinstance(call, ToolCall)]
            if len(calls) != len(returned):
                raise TypeError("A fixture script must return ToolCall values.")
            output = _output(prefix, calls)
        limit = body.get("max_output_tokens")
        produced = ceil(len(canonical_bytes(output)) / _BYTES_PER_TOKEN)
        if type(limit) is int:
            produced = min(produced, limit)
        response: dict[str, JsonValue] = {
            "id": f"resp_{prefix}",
            "object": "response",
            "status": "completed",
            "model": body.get("model"),
            "service_tier": "default"
            if openrouter is None
            else openrouter.service_tier,
            "output": output,
            "usage": {
                "input_tokens": tokens,
                "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                "output_tokens": produced,
                "output_tokens_details": {"reasoning_tokens": 0},
                "total_tokens": tokens + produced,
            },
        }
        if openrouter is not None:
            _route(response, openrouter, tokens, produced)
        return httpx.Response(200, content=canonical_bytes(response))

    return handle


def _route(
    response: dict[str, JsonValue],
    target: OpenRouterTarget,
    input_tokens: int,
    output_tokens: int,
) -> None:
    """Add the routing evidence and the charge that OpenRouter reports."""
    rates = catalog_rates(target.catalog_record, target.max_input_tokens)
    charge = Decimal(
        input_tokens * rates["prompt"] + output_tokens * rates["completion"]
    ) / Decimal(10**15) + Decimal(rates["request"]) / Decimal(10**9)
    response["model"] = target.model
    usage = response["usage"]
    assert isinstance(usage, dict)
    usage["cost"] = float(charge)
    response["openrouter_metadata"] = {
        "requested": target.model,
        "strategy": "direct",
        "attempt": 1,
        "pipeline": [],
        "is_byok": False,
        "endpoints": {
            "available": [
                {
                    "provider": target.backend_name,
                    "model": target.upstream_model,
                    "selected": True,
                }
            ]
        },
    }


def fixture_transport(
    script: FixtureScript,
    write: FixtureWriter = _intent,
    *,
    openrouter: OpenRouterTarget | None = None,
    words: Mapping[ViewWord, str] | None = None,
) -> OpenAITransport | OpenRouterTransport:
    """Return an offline transport that answers with `script`.

    Use it with `Model(..., source="fixture")`. Enter the transport with
    `async with` before the run, as for a network transport. `write` gives
    the texts of controlled participants. An exception in the script fails
    the model turn and the run reports `policy_failure`.

    The transport imitates the OpenAI Responses API. With `openrouter`, it
    imitates OpenRouter for that target instead: the same path and routing
    evidence, a reported charge, and no count requests. `words` is the
    `view.words` of the world, so that the fixture reads the renamed keys.
    """
    if not callable(script) or not callable(write):
        raise TypeError("A fixture script and a writer must be callable.")
    mock = httpx.MockTransport(
        fixture_handler(script, write, openrouter=openrouter, words=words)
    )
    # No credential: the request check then has no secret to look for.
    if openrouter is not None:
        return OpenRouterTransport("", fixture_transport=mock)
    return OpenAITransport("", fixture_transport=mock)


__all__ = [
    "FixtureScript",
    "FixtureTurn",
    "FixtureWriter",
    "MessageBrief",
    "ToolCall",
    "fixture_handler",
    "fixture_transport",
    "tool_call",
]
