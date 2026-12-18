"""Describe an actor's own action in its result."""

from mase.encoding import JsonValue, canonical_bytes
from mase.schemas import Action

# Characters of a refused message that its preview keeps.
MESSAGE_PREVIEW = 80
# Characters of the replaced text that an edit preview keeps.
EDIT_PREVIEW = 40
# Characters of a requested name that a preview keeps.
NAME_PREVIEW = 128
# Rights that a sharing preview lists.
RIGHTS_PREVIEW = 16


def action_preview(action: Action, *, committed: bool) -> dict[str, JsonValue] | None:
    """Return what the actor's result shows about the action.

    The view content keeps a committed message in full, exactly as its
    recipients receive it; a scripted policy reads it there. Model input
    shows it in full only without history (see `view.render`). Other
    previews identify the action and are bounded. A shortened
    preview has `"truncated": true`, and a refused structured message shows
    only its size, so that no preview cuts text or JSON without saying so.
    """
    arguments = action.arguments
    if not isinstance(arguments, dict):
        return None
    if action.name == "send_message":
        text = arguments.get("text")
        if isinstance(text, str):
            return {"text": text} if committed else cut("text", text, MESSAGE_PREVIEW)
        if "body" in arguments:
            body = arguments["body"]
            if committed:
                return {"body": body}
            return {"body_bytes": len(canonical_bytes(body))}
    if action.name == "edit_document":
        old = arguments.get("old_text")
        if isinstance(old, str):
            return cut("old_text", old, EDIT_PREVIEW)
    if action.name in {"create_document", "create_channel"}:
        name = arguments.get("name")
        if isinstance(name, str):
            return cut("name", name, NAME_PREVIEW)
    if action.name in {"share", "revoke", "invite", "remove_member"}:
        participant = arguments.get("participant")
        if isinstance(participant, str):
            value: dict[str, JsonValue] = {"participant": participant}
            rights = arguments.get("rights")
            if isinstance(rights, list):
                value["rights"] = rights[:RIGHTS_PREVIEW]
                if len(rights) > RIGHTS_PREVIEW:
                    value["truncated"] = True
            return value
    if action.name == "activate_worker":
        worker = arguments.get("worker")
        if isinstance(worker, str):
            return {"worker": worker}
    return None


def short_message(preview: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """Return the bounded form of a sent message's full preview."""
    text = preview.get("text")
    if isinstance(text, str):
        return cut("text", text, MESSAGE_PREVIEW)
    return {"body_bytes": len(canonical_bytes(preview.get("body")))}


def cut(key: str, text: str, limit: int) -> dict[str, JsonValue]:
    """Keep at most `limit` characters of `text`, and say when it is shorter."""
    value: dict[str, JsonValue] = {key: text[:limit]}
    if len(text) > limit:
        value["truncated"] = True
    return value
