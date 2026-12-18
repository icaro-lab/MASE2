"""Build and check the requests that write controlled message text.

The writing model sees what a participant sees: the author's instructions,
a fixed guide, a brief of each message, and the current update. The brief
names each message by a short label and its channel by its shown name. The
platform maps the labels back to the planned actions.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Self, cast

from pydantic import Field

from mase import openrouter_protocol
from mase.agents.definitions import ControlledTextPolicyDefinition, WriterFormat
from mase.encoding import InvalidJSON, JsonValue, canonical_bytes, parse_json
from mase.provider_errors import ProtocolCode
from mase.provider_protocol import ProtocolError, parse_response, user_item
from mase.provider_types import OpenRouterTarget, ProviderModel, ProviderTarget
from mase.schema_types import ActionId
from mase.schemas import Action
from mase.view.model import View
from mase.view.render import render_current, render_messages

WRITER_GUIDE = (
    "Write the text of each message in the brief below. Follow its intent. "
    "Use only its allowed facts, include each required fact, and make none of "
    "its forbidden claims. Answer with one entry for each message: its label "
    "and its text."
)
_BRIEF = f"\n\n{WRITER_GUIDE}\n\n"
MAX_WRITTEN_TEXT_CHARS = 4096

type Text = Annotated[str, Field(min_length=1, max_length=4096)]


class RenderMessage(ProviderModel):
    """Describe the text that the model writes for one `send_message` action."""

    action_id: ActionId
    intent: Text
    allowed_facts: tuple[Text, ...]
    forbidden_claims: tuple[Text, ...] = ()
    required_facts: tuple[Text, ...] = ()


class RenderPlan(ProviderModel):
    """Hold the exact actions of a turn and the texts that the model writes.

    A `send_message` action without an entry in `messages` keeps its own text.
    """

    actions: tuple[Action, ...]
    messages: tuple[RenderMessage, ...] = ()

    def checked(self) -> Self:
        """Require each message to target a different `send_message` action with text."""
        by_id = {action.action_id: action for action in self.actions}
        if len(by_id) != len(self.actions):
            raise ValueError("Render plan contains duplicate action IDs")
        selected = [message.action_id for message in self.messages]
        if len(selected) != len(set(selected)) or not set(selected) <= {
            action.action_id for action in self.actions if action.name == "send_message"
        }:
            raise ValueError("Each render target must be a different message action")
        for message in self.messages:
            if not set(message.required_facts) <= set(message.allowed_facts):
                raise ValueError("Required facts must be included in allowed facts")
            arguments = by_id[message.action_id].arguments
            if not isinstance(arguments, dict) or not isinstance(
                arguments.get("text"), str
            ):
                raise ValueError("A message action requires a text string")
        return self


@dataclass(frozen=True, slots=True)
class MessageBrief:
    """Describe one message as the writing model sees it."""

    label: str
    channel: str
    intent: str
    allowed_facts: tuple[str, ...]
    required_facts: tuple[str, ...]
    forbidden_claims: tuple[str, ...]


def message_briefs(plan: RenderPlan, view: View) -> tuple[MessageBrief, ...]:
    """Return the brief of each planned message, labelled in plan order."""
    targets = {action.action_id: action.target for action in plan.actions}
    return tuple(
        MessageBrief(
            label=f"m{index}",
            channel=view.names.resource(targets[message.action_id]),
            intent=message.intent,
            allowed_facts=message.allowed_facts,
            required_facts=message.required_facts,
            forbidden_claims=message.forbidden_claims,
        )
        for index, message in enumerate(plan.messages, start=1)
    )


def _brief_json(briefs: tuple[MessageBrief, ...]) -> str:
    entries: list[JsonValue] = []
    for brief in briefs:
        entry: dict[str, JsonValue] = {
            "label": brief.label,
            "channel": brief.channel,
            "intent": brief.intent,
        }
        for key in ("allowed_facts", "required_facts", "forbidden_claims"):
            values: tuple[str, ...] = getattr(brief, key)
            if values:
                entry[key] = list(values)
        entries.append(entry)
    return json.dumps({"messages": entries}, ensure_ascii=False, separators=(",", ":"))


def writing_instructions(
    policy: str,
    briefs: tuple[MessageBrief, ...],
    output_format: WriterFormat = "json_schema",
) -> str:
    """Return the instructions of a writing request."""
    brief = _brief_json(briefs)
    if output_format == "json_object":
        value = json.loads(brief)
        value["answer_format"] = (
            'Return one JSON object with exactly a "messages" array. '
            'Each entry has exactly "label" and "text". Copy each brief label once. '
            'Example: {"messages":[{"label":"m1","text":"Message text"}]}.'
        )
        brief = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return f"{policy}{_BRIEF}{brief}"


def policy_instructions(instructions: str) -> str:
    """Return the author's text of retained writing instructions."""
    policy, separator, _ = instructions.rpartition(_BRIEF)
    if not separator:
        raise ProtocolError("Writing instructions have no message brief")
    return policy


def retained_briefs(instructions: str) -> tuple[MessageBrief, ...]:
    """Read the message briefs back from retained writing instructions."""
    _, separator, text = instructions.rpartition(_BRIEF)
    value = (
        parse_json(text.encode(), max_bytes=len(text) * 4 + 2) if separator else None
    )
    entries = value.get("messages") if isinstance(value, dict) else None
    if not isinstance(entries, list):
        raise ProtocolError("Writing instructions have no message brief")
    briefs: list[MessageBrief] = []
    for raw in entries:
        if not isinstance(raw, dict):
            raise ProtocolError("A message brief is invalid")
        briefs.append(
            MessageBrief(
                label=str(raw["label"]),
                channel=str(raw["channel"]),
                intent=str(raw["intent"]),
                **{
                    key: tuple(
                        str(item) for item in cast(list[JsonValue], raw.get(key, []))
                    )
                    for key in ("allowed_facts", "required_facts", "forbidden_claims")
                },
            )
        )
    return tuple(briefs)


def build_request(
    target: ProviderTarget,
    definition: ControlledTextPolicyDefinition,
    plan: RenderPlan,
    view: View,
) -> bytes:
    """Return the one-step writing request for a plan and the current view."""
    capability = (
        "structured_outputs"
        if definition.output_format == "json_schema"
        else "response_format"
    )
    if (
        isinstance(target, OpenRouterTarget)
        and capability not in target.supported_parameters
    ):
        raise ProtocolError(f"Endpoint does not support {capability}")
    briefs = message_briefs(plan, view)
    labels: list[JsonValue] = [brief.label for brief in briefs]
    schema: dict[str, JsonValue] = {
        "type": "object",
        "properties": {
            "messages": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "label": {"type": "string", "enum": labels},
                        "text": {"type": "string"},
                    },
                    "required": ["label", "text"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["messages"],
        "additionalProperties": False,
    }
    request: dict[str, JsonValue] = {
        **(
            openrouter_protocol.request_options(target)
            if isinstance(target, OpenRouterTarget)
            else {}
        ),
        "model": target.model,
        "instructions": writing_instructions(
            definition.instructions, briefs, definition.output_format
        ),
        "input": [
            user_item(
                render_current(view)
                if definition.writer_input == "update"
                else render_messages(view)
            )
        ],
        "reasoning": {"effort": target.reasoning_effort},
        "service_tier": target.service_tier,
        "store": False,
        "background": False,
        "max_output_tokens": target.max_output_tokens,
        "truncation": "disabled",
        "text": {
            "format": {
                "type": "json_schema",
                "name": "controlled_text",
                "strict": True,
                "schema": schema,
            }
        },
        "include": ["reasoning.encrypted_content"],
    }
    if definition.output_format == "json_object":
        request["text"] = {"format": {"type": "json_object"}}
    return canonical_bytes(request)


def written_texts(plan: RenderPlan, answer: str) -> dict[ActionId, str]:
    """Return the text of each planned message from a structured answer."""
    try:
        decoded = parse_json(answer.encode(), max_bytes=len(answer.encode()) + 1)
    except (InvalidJSON, UnicodeEncodeError) as exc:
        raise ProtocolError(
            "Written text is not valid JSON", code=ProtocolCode.CONTROLLED_ENVELOPE
        ) from exc
    if not isinstance(decoded, dict) or set(decoded) != {"messages"}:
        raise ProtocolError(
            "Written text has an invalid envelope",
            code=ProtocolCode.CONTROLLED_ENVELOPE,
        )
    messages = decoded.get("messages")
    if not isinstance(messages, list):
        raise ProtocolError(
            "Written text has an invalid shape",
            code=ProtocolCode.CONTROLLED_ENVELOPE,
            path="/messages",
        )
    labels = {
        f"m{index}": message.action_id
        for index, message in enumerate(plan.messages, start=1)
    }
    texts: dict[ActionId, str] = {}
    for index, item in enumerate(messages):
        if (
            not isinstance(item, dict)
            or set(item) != {"label", "text"}
            or not isinstance(item["label"], str)
        ):
            raise ProtocolError(
                "A written message has an invalid shape",
                code=ProtocolCode.CONTROLLED_ENVELOPE,
                path=f"/messages/{index}",
            )
        if (
            not isinstance(item["text"], str)
            or not 1 <= len(item["text"]) <= MAX_WRITTEN_TEXT_CHARS
        ):
            raise ProtocolError(
                "Written message text is invalid",
                code=ProtocolCode.CONTROLLED_TEXT,
                path=f"/messages/{index}/text",
            )
        if item["label"] not in labels:
            raise ProtocolError(
                "Written message label is unknown",
                code=ProtocolCode.CONTROLLED_UNKNOWN,
                path=f"/messages/{index}/label",
            )
        if labels[item["label"]] in texts:
            raise ProtocolError(
                "Written message label is repeated",
                code=ProtocolCode.CONTROLLED_DUPLICATE,
                path=f"/messages/{index}/label",
            )
        texts[labels[str(item["label"])]] = item["text"]
    if set(texts) != set(labels.values()):
        raise ProtocolError(
            "Written messages differ from the plan",
            code=ProtocolCode.CONTROLLED_MISSING,
            path="/messages",
        )
    return texts


def with_texts(plan: RenderPlan, texts: dict[ActionId, str]) -> tuple[Action, ...]:
    """Return the planned actions with the written texts in their messages."""
    actions: list[Action] = []
    for action in plan.actions:
        text = texts.get(action.action_id)
        if text is None:
            actions.append(action)
            continue
        arguments = cast(dict[str, JsonValue], action.arguments)
        actions.append(
            Action.model_validate_json(
                canonical_bytes(
                    action.model_dump(mode="json")
                    | {"arguments": {**arguments, "text": text}}
                )
            )
        )
    return tuple(actions)


type TextCheck = Callable[[RenderMessage, str], str | None]


def apply_texts(
    plan: RenderPlan,
    body: bytes,
    target: ProviderTarget,
    check: TextCheck | None = None,
) -> tuple[Action, ...]:
    """Replace the text of each planned message with the model's text.

    `check` is the controller's own test of each written text. A text that
    it refuses makes the answer unusable, like a text outside the envelope.
    """
    texts = written_texts(plan, parse_response(body, target).final_text())
    if check is not None:
        for index, message in enumerate(plan.messages):
            if check(message, texts[message.action_id]) is not None:
                raise ProtocolError(
                    "A written text fails the controller's check",
                    code=ProtocolCode.CONTROLLED_CHECK,
                    path=f"/messages/{index}/text",
                )
    return with_texts(plan, texts)
