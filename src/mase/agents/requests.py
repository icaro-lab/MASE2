"""Build model requests from retained data only.

The request of a step is a pure function of the view, the spec, the policy
text, the responses of earlier steps and turns, and the logged call records.
The runtime, resume, and the verifier call these functions with the same
inputs and get the same bytes. Nothing here reads a clock or a database.
"""

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from mase.encoding import InvalidJSON, JsonValue, parse_json
from mase.provider_protocol import call_output, user_item
from mase.references import action_label
from mase.view.reasons import reason_text
from mase.view.words import PLAIN, Words

REQUEST_LAYOUT = "turn"

# A provider can refuse a request that holds a function call with a name
# outside this form. Every offered tool name has this form, so a call with
# another name was refused as `unknown_tool`. Such a call goes back to the
# model under REPLACED_CALL_NAME, which no tool can have because tool names
# have no `-`. The retained response and the call record keep the name that
# the model sent.
CALL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
REPLACED_CALL_NAME = "invalid-name"

# A provider can also refuse a request that holds a function call whose
# arguments are not the text of one JSON object. Such a call was refused as
# `unknown_tool` or `invalid_arguments`. It goes back to the model with the
# text that the model sent as the one value of a JSON object, under
# REPLACED_ARGUMENTS_KEY. The retained response keeps the text unchanged.
REPLACED_ARGUMENTS_KEY = "invalid_arguments"

type CallStatus = Literal["accepted", "refused", "read", "unfinished"]
# Returns the value of a resource at a version: a record value or document text.
type VersionValue = Callable[[str, int], JsonValue]


def _text(value: dict[str, JsonValue]) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _is_object_text(arguments: JsonValue) -> bool:
    """Return whether call arguments are the text of one JSON object.

    The size of the text does not decide. The decoder of the call applies the
    size limit of a call.
    """
    if not isinstance(arguments, str):
        return False
    try:
        parsed = parse_json(arguments, max_bytes=max(1, 4 * len(arguments)))
    except InvalidJSON:
        return False
    return isinstance(parsed, dict)


@dataclass(frozen=True, slots=True)
class CallRecord:
    """Record what the turn loop did with one function call.

    A read keeps the resource, version, shown name and kind, so its output can
    be rebuilt from the world log. A refusal can keep a detail that names
    schema fields. An unfinished call gets no output and is not sent back to
    the model.
    """

    call_id: str
    tool: str
    status: CallStatus
    reason: str | None = None
    action_id: str | None = None
    resource_id: str | None = None
    version: int | None = None
    name: str | None = None
    kind: str | None = None
    detail: str | None = None

    def to_json(self) -> dict[str, JsonValue]:
        value: dict[str, JsonValue] = {
            "call_id": self.call_id,
            "tool": self.tool,
            "status": self.status,
        }
        for key in (
            "reason",
            "action_id",
            "resource_id",
            "version",
            "name",
            "kind",
            "detail",
        ):
            item = getattr(self, key)
            if item is not None:
                value[key] = item
        return value

    @classmethod
    def from_json(cls, value: JsonValue) -> "CallRecord":
        if not isinstance(value, dict):
            raise ValueError("A call record must be an object.")
        status = value.get("status")
        if status not in ("accepted", "refused", "read", "unfinished"):
            raise ValueError("A call record has an invalid status.")
        version = value.get("version")
        return cls(
            call_id=str(value["call_id"]),
            tool=str(value["tool"]),
            status=status,
            reason=_optional(value.get("reason")),
            action_id=_optional(value.get("action_id")),
            resource_id=_optional(value.get("resource_id")),
            version=version if type(version) is int else None,
            name=_optional(value.get("name")),
            kind=_optional(value.get("kind")),
            detail=_optional(value.get("detail")),
        )


def _optional(value: JsonValue) -> str | None:
    return value if isinstance(value, str) else None


def output_text(
    call: CallRecord,
    version_value: VersionValue,
    label: str | None = None,
    *,
    words: Words = PLAIN,
) -> str | None:
    """Return the function output sent back for a call, or None.

    An accepted call needs `label`, the reference of its queued action.
    Without rounds, the answer is the status alone, because the reference
    holds the round. `words` gives the keys and values that the answer shows.
    """
    w = words
    if call.status == "unfinished":
        return None
    if call.status == "accepted":
        if label is None:
            raise ValueError("An accepted call needs its action reference.")
        if not w.rounds:
            return _text({w("status"): w("queued")})
        return _text({w("status"): w("queued"), w("action_ref"): label})
    if call.status == "refused":
        reason = reason_text(call.reason, words=w) or ""
        if call.detail:
            reason = f"{reason} ({call.detail})"
        return _text({w("status"): w("refused"), w("reason"): reason})
    if call.resource_id is None or call.version is None:
        raise ValueError("A read call record needs its resource and version.")
    key = "text" if call.kind == "document" else "value"
    return _text(
        {
            w("name"): call.name or call.resource_id,
            w("version"): call.version,
            w(key): version_value(call.resource_id, call.version),
        }
    )


@dataclass(frozen=True, slots=True)
class StepPart:
    """Hold one complete step as it goes back to the model.

    `items` are the kept output items in the form that a request repeats them.
    `outputs` pairs each kept function call with its output text, in call
    order.
    """

    items: tuple[dict[str, JsonValue], ...]
    outputs: tuple[tuple[str, str], ...]


def accepted_calls(calls: Sequence[CallRecord]) -> int:
    """Return how many calls of a step queued an action."""
    return sum(call.status == "accepted" for call in calls)


def step_part(
    kept: Sequence[dict[str, JsonValue]],
    calls: Sequence[CallRecord],
    version_value: VersionValue,
    *,
    round_number: int,
    earlier_accepted: int,
    words: Words = PLAIN,
) -> StepPart:
    """Pair the kept output items of a step with the outputs of its calls.

    `earlier_accepted` counts the calls that queued an action in earlier steps
    of the turn, so action references continue across steps. A function call
    whose name is outside `CALL_NAME` goes back as `REPLACED_CALL_NAME`. A
    function call whose arguments are not the text of a JSON object goes back
    with that text under `REPLACED_ARGUMENTS_KEY`.
    """
    by_id = {call.call_id: call for call in calls}
    labels: dict[str, str] = {}
    for call in calls:
        if call.status == "accepted":
            labels[call.call_id] = action_label(
                round_number, earlier_accepted + len(labels) + 1
            )
    items: list[dict[str, JsonValue]] = []
    outputs: list[tuple[str, str]] = []
    for item in kept:
        if item.get("type") != "function_call":
            items.append(item)
            continue
        call = by_id.get(str(item["call_id"]))
        if call is None:
            raise ValueError("A kept function call has no call record.")
        text = output_text(call, version_value, labels.get(call.call_id), words=words)
        if text is None:
            raise ValueError("A kept function call has no output.")
        name = item.get("name")
        if not (isinstance(name, str) and CALL_NAME.fullmatch(name)):
            if call.status != "refused":
                raise ValueError("A call with an invalid name was not refused.")
            item = {**item, "name": REPLACED_CALL_NAME}
        arguments = item.get("arguments")
        if not _is_object_text(arguments):
            if call.status != "refused":
                raise ValueError("A call with invalid arguments was not refused.")
            item = {**item, "arguments": _text({REPLACED_ARGUMENTS_KEY: arguments})}
        items.append(item)
        outputs.append((call.call_id, text))
    return StepPart(tuple(items), tuple(outputs))


@dataclass(frozen=True, slots=True)
class HistoryTurn:
    round: int
    user_text: str
    steps: tuple[StepPart, ...]


def window(round_number: int, memory_rounds: int | None, first_visible: int) -> range:
    """Return the earlier rounds whose turns the request keeps.

    The window counts rounds, including rounds without a turn. Zero keeps no
    earlier turn; None keeps every turn since `first_visible`. A context reset
    at round `first_visible` drops every earlier turn.
    """
    start = 0 if memory_rounds is None else max(0, round_number - memory_rounds)
    return range(max(start, first_visible), round_number)


def _step_items(step: StepPart, *, reasoning: bool) -> list[JsonValue]:
    items: list[JsonValue] = [
        item for item in step.items if reasoning or item.get("type") != "reasoning"
    ]
    items.extend(call_output(call_id, text) for call_id, text in step.outputs)
    return items


def turn_input(
    history: Sequence[HistoryTurn],
    current_text: str,
    steps: Sequence[StepPart],
) -> list[JsonValue]:
    """Return the input items: whole history turns, the current turn, its steps.

    History turns leave out reasoning items. Providers drop the reasoning of
    earlier turns, so it would only add bytes; the current turn keeps its
    reasoning, which the provider needs between a call and its output.
    """
    items: list[JsonValue] = []
    for turn in history:
        items.append(user_item(turn.user_text))
        for step in turn.steps:
            items.extend(_step_items(step, reasoning=False))
    items.append(user_item(current_text))
    for step in steps:
        items.extend(_step_items(step, reasoning=True))
    return items


@dataclass(frozen=True, slots=True)
class CurrentTurn:
    """Hold the current turn of a request, read back from its input items.

    `outputs` has one entry for each earlier step of the turn. Each entry
    pairs the call IDs of that step with their output texts, in call order.
    """

    text: str
    outputs: tuple[tuple[tuple[str, str], ...], ...]


def current_turn(items: Sequence[JsonValue]) -> CurrentTurn:
    """Return the current user text and step outputs of `turn_input` items.

    This reverses the layout of `turn_input` for the current turn, so that
    offline fixtures read requests with the same rules that build them.
    Raise `ValueError` when the items hold no user item.
    """
    start = -1
    text = ""
    for index, item in enumerate(items):
        if isinstance(item, dict) and item.get("role") == "user":
            start, text = index, str(item["content"])
    if start < 0:
        raise ValueError("The request input holds no user item.")
    steps: list[tuple[tuple[str, str], ...]] = []
    run: list[tuple[str, str]] = []
    for item in items[start + 1 :]:
        if isinstance(item, dict) and item.get("type") == "function_call_output":
            run.append((str(item["call_id"]), str(item["output"])))
        elif run:
            steps.append(tuple(run))
            run = []
    if run:
        steps.append(tuple(run))
    return CurrentTurn(text, tuple(steps))
