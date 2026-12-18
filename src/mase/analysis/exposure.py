"""Resolve ordinary and historical message deliveries from verified tables."""

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal, cast

from mase.analysis.rows import RunTables
from mase.references import message_reference

# A "kept_" kind is a message that a channel shows again in a later round; see
# `ChannelSpec.keep_rounds`.
type MessageKind = Literal[
    "message", "history_message", "kept_message", "kept_history_message"
]
_KINDS: frozenset[str] = frozenset(
    {"message", "history_message", "kept_message", "kept_history_message"}
)


@dataclass(frozen=True, slots=True)
class MessageDelivery:
    """Describe one message occurrence in a participant view.

    Use the reference within one execution. `message_label` is the short
    reference that models see when `view.message_refs` is on, such as
    "Ada:4.1"; it maps a citation in model text to the message.
    `source_sequence` is the world event that made the delivery possible, as
    in `deliveries.csv`. Delivery does not establish that a provider processed
    the view or that the participant understood it.
    """

    message_ref: str
    message_label: str
    message_sequence: int
    view_sequence: int
    delivery_round: int
    sender_id: str
    sender: str
    recipient_id: str
    recipient: str
    channel: str
    kind: MessageKind
    source_sequence: int


def iter_message_deliveries(tables: RunTables) -> Iterator[MessageDelivery]:
    """Yield every message exposure, including repeats, in table order."""
    messages = {row.sequence: row for row in tables.messages}
    actions = {row.sequence: row for row in tables.actions}
    for row in tables.deliveries:
        if row.kind not in _KINDS:
            continue
        origin = (
            int(row.item)
            if row.kind.endswith("history_message")
            else row.source_sequence
        )
        message = messages.get(origin) if origin is not None else None
        action = actions.get(origin) if origin is not None else None
        if (
            message is None
            or action is None
            or action.action_id is None
            or action.action != "send_message"
            or action.outcome != "committed"
            or action.participant_id != message.sender_id
            or row.source_sequence is None
            or message.sequence >= row.sequence
        ):
            raise ValueError("A message delivery has an inconsistent origin")
        yield MessageDelivery(
            message_ref=message_reference(message.sender_id, action.action_id),
            message_label=message.message_label,
            message_sequence=message.sequence,
            view_sequence=row.sequence,
            delivery_round=row.round,
            sender_id=message.sender_id,
            sender=message.sender,
            recipient_id=row.recipient_id,
            recipient=row.recipient,
            channel=message.channel,
            kind=cast("MessageKind", row.kind),
            source_sequence=row.source_sequence,
        )
