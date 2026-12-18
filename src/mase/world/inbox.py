"""Derive delivery entries from an event's result and effects.

One pure function decides who receives what. The engine stores its output in
the inbox table. The verifier derives the same entries from the log.
"""

from collections import defaultdict
from dataclasses import dataclass
from enum import StrEnum

from mase.schema_types import ParticipantId
from mase.world.access import READ, RowStatus
from mase.world.effects import AccessChanged, Effect, MessageSent, NoticeIssued
from mase.world.state import StateView


class EntryKind(StrEnum):
    RESULT = "result"
    MESSAGE = "message"
    NOTICE = "notice"
    HISTORY = "history_message"


@dataclass(frozen=True, slots=True)
class Entry:
    """Name one item that waits for delivery to one participant.

    `ref` is the notice's effect index, or the message sequence of a history
    entry. Message and history entries need `read` on `channel_id` at delivery.
    """

    participant: ParticipantId
    sequence: int
    slot: int
    kind: EntryKind
    round: int
    channel_id: str | None = None
    ref: int = 0


def recipients(
    state: StateView, channel_id: str, sender: ParticipantId
) -> tuple[ParticipantId, ...]:
    """Return who receives a message sent now: the active readers but the sender.

    The world log does not list them; each reader derives them from the
    access rows at the message's place in the log.
    """
    return tuple(
        row.holder
        for row in state.rows(channel_id, READ)
        if row.status is RowStatus.ACTIVE and row.holder != sender
    )


def derive(
    state: StateView,
    sequence: int,
    actor: ParticipantId | None,
    effects: tuple[Effect, ...],
) -> list[Entry]:
    """Return the entries of one event. Call it after its effects are applied.

    The actor receives its result. Each active reader of a channel other than
    the sender receives a message sent to it. Each notice goes to its
    recipient. A read row on a channel that keeps history adds its earlier
    messages.
    """
    round_number = state.round
    slots: dict[ParticipantId, int] = defaultdict(int)
    entries: list[Entry] = []

    def add(
        participant: ParticipantId,
        kind: EntryKind,
        channel_id: str | None = None,
        ref: int = 0,
    ) -> None:
        entries.append(
            Entry(
                participant,
                sequence,
                slots[participant],
                kind,
                round_number,
                channel_id,
                ref,
            )
        )
        slots[participant] += 1

    if actor is not None:
        add(actor, EntryKind.RESULT)
    for index, effect in enumerate(effects):
        if isinstance(effect, MessageSent):
            for member in recipients(state, effect.channel_id, effect.sender):
                add(member, EntryKind.MESSAGE, effect.channel_id)
        elif isinstance(effect, NoticeIssued):
            add(effect.recipient, EntryKind.NOTICE, ref=index)
        elif (
            isinstance(effect, AccessChanged)
            and effect.right == READ
            and effect.to_status is RowStatus.ACTIVE
            and effect.from_status is not RowStatus.ACTIVE
        ):
            settings = state.channel(effect.resource_id)
            if settings is not None and settings.history_for_newcomers:
                for message in state.message_sequences(effect.resource_id):
                    if message < sequence:
                        add(
                            effect.holder,
                            EntryKind.HISTORY,
                            effect.resource_id,
                            message,
                        )
    return entries
