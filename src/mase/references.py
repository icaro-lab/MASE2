"""Derive the references that participants see for actions and messages."""

from uuid import NAMESPACE_URL, uuid5

MESSAGE_NAMESPACE = uuid5(NAMESPACE_URL, "https://mase.invalid/message")


def message_reference(participant: str, action_id: str) -> str:
    """Return a stable reference for use within one execution.

    Use the execution ID with this reference when combining runs.
    """
    return str(uuid5(MESSAGE_NAMESPACE, f"{participant}:{action_id}"))


def action_label(round_number: int, ordinal: int) -> str:
    """Return the reference that a model sees for one of its own actions.

    `ordinal` counts the participant's accepted actions in the round from 1.
    The world applies each participant's actions in proposal order, so the
    result of the action has the same position among the round's results.
    """
    return f"{round_number}.{ordinal}"
