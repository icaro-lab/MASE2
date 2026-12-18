"""Give each refusal reason one short phrase for the agent view.

The codes come from the world rules, the codec, and the turn loop. Tables and
the verifier keep the codes. Agents see the phrases. A word in braces is a
MASE word that follows `view.words`; see `mase.view.words`.
"""

from mase.encoding import JsonValue
from mase.view.words import PLAIN, Words

REASONS: dict[str, str] = {
    "already_granted": "the participant already has these rights",
    "already_invited": "an invitation or request is already open",
    "already_member": "you are already a member",
    "ambiguous_target": "the name matches more than one {resource}; use another action",
    "cannot_remove_owner": "the owner cannot be removed",
    "channel_budget": "channel message budget reached for this round",
    "closed": "the channel is closed",
    "creator_limit": "you reached your creation limit",
    "document_not_allowed": "this document cannot be passed on",
    "invalid_arguments": "the arguments are not valid for this action",
    "invalid_body": "the message body does not match the schema of the channel",
    "invalid_result": "the action produced an invalid value",
    "invalid_value": "the value does not match the schema of the record",
    "invite_only": "the channel takes members by invitation only",
    "invite_self": "you cannot invite yourself",
    "leave_disabled": "membership is fixed for this channel",
    "lifetime_limit": "the lifetime is above the limit",
    "member_limit": "the channel is full",
    "message_form": "this channel takes the other message form: {text} or {body}",
    "message_limit": "message limit reached",
    "name_exists": "you already have a {resource} with this name",
    "no_invitation": "you have no open invitation to this channel",
    "no_permission": "no permission",
    "no_request": "the participant has no open join request",
    "not_a_slot": "the participant cannot be started as a worker",
    "not_allowed": "the participant is not allowed in this channel",
    "not_granted": "the participant has none of these rights from you",
    "not_member": "the participant is not a member",
    "old_text_not_found": "the text to replace was not found",
    "old_text_not_unique": "the text to replace occurs more than once",
    "outside_ceiling": "that participant cannot receive this right on this {resource}",
    "scope_limit": "a shared creation limit is reached",
    "share_self": "you cannot share with yourself",
    "size_limit": "the text is too large",
    "slot_busy": "the worker is already running",
    "total_limit": "the total size limit is reached",
    "type_not_allowed": "this file type is not allowed",
    "unknown_action": "unknown action",
    "unknown_participant": "unknown participant",
    "unknown_right": "unknown right",
    "unknown_target": "no permission",
    "unknown_type": "unknown file type",
    "unknown_version": "unknown document version",
    "version_conflict": "the version changed",
    "wrong_target": "this action does not apply to that {resource}",
    "action_limit": "too many actions in this turn",
    "read_limit": "read limit reached",
    "unknown_tool": "unknown tool",
    "duplicate_call": "this call ID was already used in this turn",
    "unfinished": "the call was not finished",
    "stopped": "the run stopped before the action was applied",
}


def reason_text(
    code: str | None, details: JsonValue = None, *, words: Words = PLAIN
) -> str | None:
    """Return the phrase for a reason code with the facts that the details add.

    A version conflict adds the current version. A custom action refusal adds
    the message that the project wrote for the actor. `words` gives the
    words that the phrase shows; the project's message keeps its text.
    """
    if code is None:
        return None
    phrase = REASONS.get(code)
    text = code.replace("_", " ") if phrase is None else words.text(phrase)
    if not isinstance(details, dict):
        return text
    if code == "version_conflict" and type(details.get("current_version")) is int:
        text = f"{text}; current version is {details['current_version']}"
    message = details.get("message")
    if isinstance(message, str) and message:
        text = f"{text}: {message}"
    return text
