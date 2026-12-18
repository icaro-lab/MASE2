"""Name each word that MASE writes into the input of a model participant.

`ViewSettings.words` gives a world other words for these MASE words, and
`ViewSettings.show_rounds` hides the round numbers. The renderer of the
update, the tool builder, the call decoder and the tool answers read both
settings through `Words`. The world, the logs, the tables and the decision
records keep the MASE words.

A word of the closed set is an identifier that MASE writes and that no
declaration chooses: a key of the update or of a tool answer, a fixed value
that names a status or a kind, a built-in tool name, a built-in parameter
name, or a word that MASE sentences use for the update and for rounds.
Names, custom actions and their arguments, rights, join modes, inviters and
media types come from the declaration, so they keep their declared text.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, get_args

type ViewWord = Literal[
    # Keys of the update and of tool answers.
    "round",
    "you",
    "name",
    "final_round",
    "documents",
    "records",
    "channels",
    "joinable_channels",
    "other_access",
    "invitations",
    "pending_joins",
    "join_requests",
    "inherited_documents",
    "earlier_messages",
    "messages",
    "results",
    "notices",
    "type",
    "version",
    "value",
    "text",
    "body",
    "you_can",
    "size_bytes",
    "note",
    "owner",
    "members",
    "invited",
    "join",
    "channel",
    "status",
    "from",
    "participant",
    "kind",
    "factory",
    "max_bytes",
    "remaining_creations",
    "allowed_types",
    "allowed_members",
    "join_mode",
    "inviters",
    "allow_leave",
    "max_members",
    "max_lifetime_rounds",
    "slots",
    "available",
    "document",
    "message_ref",
    "action",
    "action_ref",
    "target",
    "preview",
    "reason",
    "created",
    "truncated",
    "body_bytes",
    "old_text",
    "rights",
    "worker",
    "notice",
    "by",
    "resource",
    "ends_round",
    # Fixed values.
    "done",
    "not applied",
    "refused",
    "queued",
    "waiting_for_approval",
    "record",
    "invitation_accepted",
    "invitation_declined",
    "join_requested",
    "join_accepted",
    "join_declined",
    "joined",
    "removed",
    "left",
    "channel_closed",
    "channel_expired",
    "access_granted",
    "access_revoked",
    "worker_started",
    "worker_ended",
    "turn_not_processed",
    "expired",
    "revoked",
    "parent_closed",
    # Built-in tool names.
    "read_document",
    "read_record",
    "set_record",
    "create_document",
    "write_document",
    "append_document",
    "edit_document",
    "send_message",
    "create_channel",
    "invite",
    "respond_invitation",
    "join_channel",
    "leave_channel",
    "remove_member",
    "close_channel",
    "share",
    "revoke",
    "activate_worker",
    # Parameter names.
    "expected_version",
    "media_type",
    "new_text",
    "lifetime_rounds",
    "accept",
    # Words in MASE sentences.
    "update",
]

# Keys of the update and of the tool answers.
UPDATE_KEYS: tuple[str, ...] = (
    "round",
    "you",
    "name",
    "final_round",
    "documents",
    "records",
    "channels",
    "joinable_channels",
    "other_access",
    "invitations",
    "pending_joins",
    "join_requests",
    "inherited_documents",
    "earlier_messages",
    "messages",
    "results",
    "notices",
    "type",
    "version",
    "value",
    "text",
    "body",
    "you_can",
    "size_bytes",
    "note",
    "owner",
    "members",
    "invited",
    "join",
    "channel",
    "status",
    "from",
    "participant",
    "kind",
    "factory",
    "max_bytes",
    "remaining_creations",
    "allowed_types",
    "allowed_members",
    "join_mode",
    "inviters",
    "allow_leave",
    "max_members",
    "max_lifetime_rounds",
    "slots",
    "available",
    "document",
    "message_ref",
    "action",
    "action_ref",
    "target",
    "preview",
    "reason",
    "created",
    "truncated",
    "body_bytes",
    "old_text",
    "rights",
    "worker",
    "notice",
    "by",
    "resource",
    "ends_round",
)

RESULT_STATUSES: tuple[str, ...] = ("done", "not applied", "refused")
ANSWER_STATUSES: tuple[str, ...] = ("queued", "refused")
RESOURCE_KINDS: tuple[str, ...] = ("record", "document", "channel", "factory")
FACTORY_KINDS: tuple[str, ...] = ("document", "channel", "worker")
NOTICE_KINDS: tuple[str, ...] = (
    "invited",
    "invitation_accepted",
    "invitation_declined",
    "join_requested",
    "join_accepted",
    "join_declined",
    "joined",
    "removed",
    "left",
    "channel_closed",
    "channel_expired",
    "access_granted",
    "access_revoked",
    "worker_started",
    "worker_ended",
    "turn_not_processed",
)
WORKER_END_REASONS: tuple[str, ...] = ("expired", "revoked", "parent_closed")

# Fixed values: the statuses of results and tool answers, the status of a
# join request, resource and factory kinds, notice kinds, and the reasons
# why a worker ended.
FIXED_VALUES: tuple[str, ...] = tuple(
    dict.fromkeys(
        (
            *RESULT_STATUSES,
            *ANSWER_STATUSES,
            "waiting_for_approval",
            *RESOURCE_KINDS,
            *FACTORY_KINDS,
            *NOTICE_KINDS,
            *WORKER_END_REASONS,
        )
    )
)

TOOL_NAMES: tuple[str, ...] = (
    "read_document",
    "read_record",
    "set_record",
    "create_document",
    "write_document",
    "append_document",
    "edit_document",
    "send_message",
    "create_channel",
    "invite",
    "respond_invitation",
    "join_channel",
    "leave_channel",
    "remove_member",
    "close_channel",
    "share",
    "revoke",
    "activate_worker",
)

# The parameters of each built-in tool, the two parameters that MASE adds to
# the tool of a custom action, and the keys of a document that
# `activate_worker` passes on.
TOOL_PARAMETERS: tuple[tuple[str, ...], ...] = (
    ("target",),
    ("target", "expected_version", "value"),
    ("target", "name", "text", "media_type"),
    ("target", "expected_version", "text"),
    ("target", "expected_version", "old_text", "new_text"),
    ("target", "text", "body"),
    ("target", "name", "invite", "lifetime_rounds"),
    ("target", "participant"),
    ("target", "accept", "participant"),
    ("target", "participant", "rights"),
    ("target", "worker", "lifetime_rounds", "documents"),
    ("target", "expected_version"),
    ("document", "version"),
)
PARAMETERS: tuple[str, ...] = tuple(
    dict.fromkeys(name for names in TOOL_PARAMETERS for name in names)
)

# Words that MASE sentences use: the name of the update, and the word round.
SENTENCE_WORDS: tuple[str, ...] = ("update", "round")

# Each group of the closed set, with its name in the documentation.
WORD_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Keys of the update and of tool answers", UPDATE_KEYS),
    ("Fixed values", FIXED_VALUES),
    ("Built-in tool names", TOOL_NAMES),
    ("Parameter names", PARAMETERS),
    ("Words in MASE sentences", SENTENCE_WORDS),
)

VIEW_WORDS: frozenset[str] = frozenset(
    word for _, words in WORD_GROUPS for word in words
)
if VIEW_WORDS != frozenset(get_args(ViewWord.__value__)):
    raise RuntimeError("ViewWord differs from the groups of view words.")

# Key sets of the JSON objects that MASE writes into model input. Two words
# in one set must keep different shown words.
_OBJECTS: tuple[tuple[str, ...], ...] = (
    (
        "round",
        "you",
        "documents",
        "records",
        "channels",
        "joinable_channels",
        "other_access",
        "invitations",
        "pending_joins",
        "join_requests",
        "inherited_documents",
        "earlier_messages",
        "messages",
        "results",
        "notices",
    ),
    ("name", "final_round"),
    ("name", "type", "version", "you_can", "size_bytes", "note", "text"),
    ("name", "version", "value", "you_can"),
    ("name", "you_can", "owner", "members", "invited"),
    ("name", "join"),
    ("channel", "status"),
    ("channel", "you_can", "from"),
    ("channel", "participant"),
    ("name", "kind", "factory", "you_can"),
    (
        "kind",
        "max_bytes",
        "remaining_creations",
        "allowed_types",
        "max_members",
        "max_lifetime_rounds",
        "allowed_members",
        "join_mode",
        "inviters",
        "allow_leave",
        "slots",
        "documents",
    ),
    ("participant", "available"),
    ("document", "version"),
    ("channel", "from", "message_ref", "round", "text", "body"),
    (
        "action",
        "action_ref",
        "target",
        "round",
        "status",
        "message_ref",
        "preview",
        "reason",
        "version",
        "created",
    ),
    (
        "text",
        "body",
        "body_bytes",
        "truncated",
        "old_text",
        "name",
        "participant",
        "rights",
        "worker",
    ),
    (
        "notice",
        "channel",
        "by",
        "resource",
        "rights",
        "ends_round",
        "documents",
        "worker",
        "reason",
    ),
    ("name", "version"),
    ("status", "action_ref", "reason"),
    ("name", "version", "text", "value"),
    *TOOL_PARAMETERS,
)
# Values of one field. Two values in one set must keep different shown words.
_VALUE_SETS: tuple[tuple[str, ...], ...] = (
    RESULT_STATUSES,
    ANSWER_STATUSES,
    RESOURCE_KINDS,
    FACTORY_KINDS,
    NOTICE_KINDS,
    WORKER_END_REASONS,
    TOOL_NAMES,
)

SHOWN_WORD = re.compile(r"[a-z][a-z0-9_]{0,63}")

# MASE text that names a round: a clause of a refusal phrase, or a sentence.
_ROUND_CLAUSE = re.compile(r" for this round\b")
_ROUND_SENTENCE = re.compile(r"\s*[^.]*\bround\b[^.]*\.")
_ROUND = re.compile(r"\bround\b")


def word_conflicts(words: Mapping[str, str]) -> list[str]:
    """Return a description of each pair of words that would show the same word.

    Two keys of one JSON object, two values of one field, or two built-in
    tools must keep different shown words. A word that is not renamed shows
    itself, so a replacement must also differ from the other words of its
    object.
    """
    found: list[str] = []
    for group in (*_OBJECTS, *_VALUE_SETS):
        seen: dict[str, str] = {}
        for word in group:
            shown = words.get(word, word)
            other = seen.get(shown)
            if other is not None and other != word:
                pair = f"{other} and {word} both show {shown}"
                if pair not in found:
                    found.append(pair)
            seen[shown] = word
    return found


class _Lookup(dict[str, str]):
    """Give `str.format_map` the shown word of each MASE word."""

    def __init__(self, words: "Words") -> None:
        super().__init__()
        self._words = words

    def __missing__(self, key: str) -> str:
        if key not in VIEW_WORDS:
            raise KeyError(key)
        return self._words(key)


@dataclass(frozen=True, slots=True)
class Words:
    """Give the words that one world shows to its model participants.

    `renamed` maps a MASE word to its shown word. `rounds` is False when
    the world hides round numbers.
    """

    renamed: Mapping[str, str] = field(default_factory=dict[str, str])
    rounds: bool = True

    @property
    def plain(self) -> bool:
        """Return True when the world shows every MASE word and round."""
        return not self.renamed and self.rounds

    def __call__(self, word: str) -> str:
        """Return the shown word of a MASE key, value or parameter."""
        return self.renamed.get(word, word)

    def tool(self, name: str) -> str:
        """Return the shown name of a tool. A custom action keeps its name."""
        return self.renamed.get(name, name) if name in TOOL_NAMES else name

    def tool_code(self, shown: str) -> str:
        """Return the MASE name of a built-in tool that shows `shown`.

        Any other name, such as a custom action or an unknown name, is
        returned as given.
        """
        for name in TOOL_NAMES:
            if self.renamed.get(name, name) == shown:
                return name
        return shown

    def text(self, template: str) -> str:
        """Return a MASE sentence as the model reads it.

        A word in braces, such as `{update}`, is a MASE word. Without
        rounds, a refusal phrase loses its clause "for this round", and each
        sentence that names a round is left out. With rounds, the word
        round becomes its shown word.
        """
        if self.rounds:
            if "round" in self.renamed:
                template = _ROUND.sub(self.renamed["round"], template)
        else:
            template = _ROUND_SENTENCE.sub("", _ROUND_CLAUSE.sub("", template))
        return template.format_map(_Lookup(self))


PLAIN = Words()
