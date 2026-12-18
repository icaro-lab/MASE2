"""Render a `View` as `participant` JSON text for a model.

The text keeps a fixed key order. Empty sections are omitted. Other agents'
text stays inside JSON string values and is never changed. The renderer is
pure: the same view gives the same bytes. It writes each MASE key, fixed
value and tool name through the view's `Words`, so `view.words` and
`view.show_rounds` change only the words and the round numbers.
"""

import json

from mase.encoding import JsonValue
from mase.view.model import (
    ChannelView,
    DocumentView,
    FactoryView,
    MessageView,
    NoticeView,
    RecordView,
    ResultView,
    View,
)
from mase.view.reasons import reason_text
from mase.view.words import Words
from mase.world.results import short_message

VIEW_FORMAT = "participant"


def _text(value: dict[str, JsonValue]) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _actions(value: dict[str, JsonValue], you_can: tuple[str, ...], w: Words) -> None:
    """Add `you_can` when it names an action; an empty list says nothing."""
    if you_can:
        value[w("you_can")] = [w.tool(name) for name in you_can]


def _you(view: View) -> dict[str, JsonValue]:
    w = view.words
    you: dict[str, JsonValue] = {w("name"): view.you}
    if view.horizon is not None:
        you[w("final_round")] = view.horizon
    return you


def _document(item: DocumentView, w: Words) -> dict[str, JsonValue]:
    value: dict[str, JsonValue] = {
        w("name"): item.name,
        w("type"): item.type,
        w("version"): item.version,
    }
    _actions(value, item.you_can, w)
    if item.text is None:
        value[w("size_bytes")] = item.size
        value[w("note")] = w.text("large document; use {read_document}")
    else:
        value[w("text")] = item.text
    return value


def _record(item: RecordView, w: Words) -> dict[str, JsonValue]:
    value: dict[str, JsonValue] = {
        w("name"): item.name,
        w("version"): item.version,
        w("value"): item.value,
    }
    _actions(value, item.you_can, w)
    return value


def _channel(item: ChannelView, w: Words) -> dict[str, JsonValue]:
    value: dict[str, JsonValue] = {w("name"): item.name}
    _actions(value, item.you_can, w)
    if item.owner is not None:
        value[w("owner")] = item.owner
    if item.members is not None:
        value[w("members")] = list(item.members)
    if item.invited:
        value[w("invited")] = list(item.invited)
    return value


def _message(item: MessageView, *, refs: bool, w: Words) -> dict[str, JsonValue]:
    value: dict[str, JsonValue] = {w("channel"): item.channel, w("from"): item.sender}
    if refs:
        value[w("message_ref")] = item.label
    if w.rounds:
        value[w("round")] = item.round
    if item.text is not None:
        value[w("text")] = item.text
    else:
        value[w("body")] = item.body
    return value


def _result(
    item: ResultView, *, refs: bool, whole: bool, w: Words
) -> dict[str, JsonValue]:
    """Return one result with the preview that describes its action.

    The preview appears with every result, so a result stays clear after its
    call has left the request. A sent message comes back in full only when
    `whole` is set, that is, without history; otherwise its call in the
    history holds it, and the preview shows its start. Without rounds, the
    result has no round and no action reference, because the reference
    holds the round.
    """
    value: dict[str, JsonValue] = {w("action"): w.tool(item.action)}
    if w.rounds:
        value[w("action_ref")] = item.label
    value[w("target")] = item.target
    if w.rounds:
        value[w("round")] = item.round
    value[w("status")] = w(item.status)
    if refs and item.message_label is not None:
        value[w("message_ref")] = item.message_label
    preview = item.preview
    if isinstance(preview, dict) and item.message_label is not None and not whole:
        preview = short_message(preview)
    if isinstance(preview, dict):
        preview = {w(key): entry for key, entry in preview.items()}
    if preview is not None:
        value[w("preview")] = preview
    reason = (
        item.reason if w.plain else reason_text(item.reason_code, item.details, words=w)
    )
    if reason is not None:
        value[w("reason")] = reason
    if item.version is not None:
        value[w("version")] = item.version
    if item.created:
        value[w("created")] = list(item.created)
    return value


def _notice(item: NoticeView, w: Words) -> dict[str, JsonValue]:
    if w.plain:
        return {"notice": item.kind, **item.fields}
    value: dict[str, JsonValue] = {w("notice"): w(item.kind)}
    for key, entry in item.fields.items():
        if key == "ends_round" and not w.rounds:
            continue
        if key == "documents" and isinstance(entry, list):
            entry = [
                {w(name): part for name, part in pin.items()}
                if isinstance(pin, dict)
                else pin
                for pin in entry
            ]
        elif key == "reason" and item.kind == "worker_ended" and isinstance(entry, str):
            entry = w(entry)
        value[w(key)] = entry
    return value


def _events(view: View, value: dict[str, JsonValue]) -> None:
    refs = view.message_refs
    w = view.words
    if view.earlier_messages:
        value[w("earlier_messages")] = [
            _message(item, refs=refs, w=w) for item in view.earlier_messages
        ]
    if view.messages:
        value[w("messages")] = [
            _message(item, refs=refs, w=w) for item in view.messages
        ]
    if view.results:
        value[w("results")] = [
            _result(item, refs=refs, whole=view.whole_messages, w=w)
            for item in view.results
        ]
    if view.notices:
        value[w("notices")] = [_notice(item, w) for item in view.notices]


def _factory(item: FactoryView, w: Words) -> dict[str, JsonValue]:
    value: dict[str, JsonValue] = {
        w("kind"): w(item.kind),
        **{w(key): limit for key, limit in item.limits.items()},
    }
    if item.kind == "document":
        value[w("allowed_types")] = list(item.allowed_types)
    elif item.kind == "channel":
        value.update(
            {
                w("allowed_members"): list(item.allowed_members),
                w("join_mode"): item.join_mode,
                w("inviters"): item.inviters,
                w("allow_leave"): item.allow_leave,
            }
        )
    else:
        value[w("slots")] = [
            {w("participant"): slot.participant, w("available"): slot.available}
            for slot in item.slots
        ]
        value[w("documents")] = [
            {w("document"): pin.document, w("version"): pin.version}
            for pin in item.documents
        ]
    return value


def current_value(view: View) -> dict[str, JsonValue]:
    """Return the full turn content: state and events."""
    w = view.words
    value: dict[str, JsonValue] = {}
    if w.rounds:
        value[w("round")] = view.round
    value[w("you")] = _you(view)
    if view.documents:
        value[w("documents")] = [_document(item, w) for item in view.documents]
    if view.records:
        value[w("records")] = [_record(item, w) for item in view.records]
    if view.channels:
        value[w("channels")] = [_channel(item, w) for item in view.channels]
    if view.joinable:
        value[w("joinable_channels")] = [
            {w("name"): item.name, w("join"): item.join_mode} for item in view.joinable
        ]
    shown = {
        item.resource_id for item in (*view.documents, *view.records, *view.channels)
    }
    other: list[JsonValue] = []
    invitations: list[JsonValue] = []
    pending_joins: list[JsonValue] = []
    join_requests: list[JsonValue] = []
    for item in view.permissions:
        join_requests.extend(
            {w("channel"): item.resource, w("participant"): actor}
            for actor in item.join_requests
        )
        if item.pending_membership == "request":
            pending_joins.append(
                {w("channel"): item.resource, w("status"): w("waiting_for_approval")}
            )
        if item.pending_membership == "invite":
            invitation: dict[str, JsonValue] = {
                w("channel"): item.resource,
                w("you_can"): [w.tool("respond_invitation")],
            }
            if item.invited_by is not None:
                invitation[w("from")] = item.invited_by
            invitations.append(invitation)
        if item.rights and item.resource_id not in shown:
            entry: dict[str, JsonValue] = {
                w("name"): item.resource,
                w("kind"): w(item.kind),
            }
            if item.factory:
                entry[w("factory")] = _factory(item.factory, w)
            _actions(entry, view.available_actions.get(item.resource_id, ()), w)
            other.append(entry)
    if other:
        value[w("other_access")] = other
    if invitations:
        value[w("invitations")] = invitations
    if pending_joins:
        value[w("pending_joins")] = pending_joins
    if join_requests:
        value[w("join_requests")] = join_requests
    if view.inherited:
        value[w("inherited_documents")] = [
            {**_document(item, w), w("note"): w.text("fixed copy given at your start")}
            for item in view.inherited
        ]
    _events(view, value)
    return value


def history_value(view: View) -> dict[str, JsonValue]:
    """Return the events of a past turn: messages, results and notices.

    The text depends only on that turn, so a past turn reads the same in
    every later request. Without rounds, the turn has no round number.
    """
    value: dict[str, JsonValue] = {}
    if view.words.rounds:
        value[view.words("round")] = view.round
    _events(view, value)
    return value


def messages_value(view: View) -> dict[str, JsonValue]:
    """Return the participant's name and the messages of the turn.

    The value has no document, record, channel, result or notice. A controlled
    participant with `writer_input="messages"` gives it to its writing model.
    """
    w = view.words
    value: dict[str, JsonValue] = {}
    if w.rounds:
        value[w("round")] = view.round
    value[w("you")] = _you(view)
    refs = view.message_refs
    if view.earlier_messages:
        value[w("earlier_messages")] = [
            _message(item, refs=refs, w=w) for item in view.earlier_messages
        ]
    if view.messages:
        value[w("messages")] = [
            _message(item, refs=refs, w=w) for item in view.messages
        ]
    return value


def render_current(view: View) -> str:
    return _text(current_value(view))


def render_messages(view: View) -> str:
    return _text(messages_value(view))


def render_history(view: View) -> str:
    return _text(history_value(view))
