"""Supply the world instructions for tool-using model participants.

The specification saves the primer so a run keeps the exact
instructions that its model participants received.
"""

from typing import TYPE_CHECKING

from mase.world.resources import ChannelFactory

if TYPE_CHECKING:
    from mase.schemas import ExecutionSpec

# Each part is (feature, text). The default primer keeps a part only when the
# world has its feature; "all" parts are always kept. `PRIMER` holds every
# part, so it is the text for a world with every feature.
_PARTS: tuple[tuple[str, str], ...] = (
    (
        "all",
        """How this world works:

- Rounds count from 0. The round value in your update is the current
  round. While active, you get one turn per round.

- Each turn starts with a JSON update. It contains permitted resources,
  messages, action results, and notices. The you_can lists describe
  actions available on the resources shown. A resource without you_can
  allows no actions.

- In a turn you can make several tool calls, in one reply or in several
  replies. Each tool call gets an answer. Your turn ends when you reply
  without a tool call. If you have nothing to do, reply without a tool
  call.

- Your turn uses a fixed view of the world for that round. Reads answer
  at once and show the state at the start of the round.""",
    ),
    ("documents", "\n  Use read_document for a document marked large."),
    (
        "hidden_records",
        "\n  Use read_record for a readable record omitted from the update.",
    ),
    (
        "all",
        """

- An action call gets an immediate refusal, or "queued" when the
  action is queued. Each call queues one more action. The world
  applies queued actions after all participants end their turns. An
  action queued in round N takes effect at the end of round N. Your
  next update reports each result with the same action_ref.

- The world checks permissions and other action rules before applying
  an action.""",
    ),
    (
        "versions",
        """ For expected_version, supply the version shown in your
  update or read result. A stale version can cause a refusal. If no
  version is shown, use null.""",
    ),
    (
        "channels",
        """

- Channel messages become available to permitted recipients from the
  next round. Plain text outside tool calls is not delivered to other
  participants.""",
    ),
    (
        "created",
        """

- Resources created by participants use names such as Ada/plan.md.
  Use the resource names shown in your update.""",
    ),
)

PRIMER = "".join(text for _, text in _PARTS)

PRIMER_NOTES = """\
- Your update includes a private notes document. Among participants,
  only you have read and write rights to it. Document tools update it."""


def features(spec: "ExecutionSpec") -> frozenset[str]:
    """Return the primer features that the world has."""
    documents = bool(
        spec.documents
        or spec.view.private_notes
        or any(item.kind in {"document", "worker"} for item in spec.factories)
    )
    found = {"all"}
    if documents:
        found.add("documents")
    if spec.records and any(item.shown is not None for item in spec.participants):
        found.add("hidden_records")
    if spec.records or documents:
        found.add("versions")
    if spec.channels or any(
        isinstance(item, ChannelFactory) for item in spec.factories
    ):
        found.add("channels")
    if spec.factories or spec.view.private_notes:
        found.add("created")
    return frozenset(found)


def default_primer(spec: "ExecutionSpec") -> str:
    """Return the default primer for this world: the parts for its features.

    Start a custom primer from this text to keep its rules; set the result,
    edited, as `view.primer`.
    """
    present = features(spec)
    return "".join(text for feature, text in _PARTS if feature in present)


def primer_text(spec: "ExecutionSpec") -> str | None:
    """Return the primer of the spec, with the notes line when notes are on.

    The default primer keeps only the parts for features the world has; the
    spec holds every input, so the text is rebuilt exactly. Other text is
    used as given.
    """
    primer = spec.view.primer
    if primer is None:
        return None
    if primer == PRIMER:
        primer = default_primer(spec)
    if spec.view.private_notes:
        return f"{primer}\n{PRIMER_NOTES}"
    return primer


def instructions(spec: "ExecutionSpec", policy_instructions: str) -> str:
    """Return the full model instructions: primer first, then the policy text."""
    primer = primer_text(spec)
    if primer is None:
        return policy_instructions
    return f"{primer}\n\n{policy_instructions}"
