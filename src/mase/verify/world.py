"""Verify one streamed world log: re-run the rules and check invariants."""

from collections.abc import Generator, Iterator
from typing import Protocol

from mase.encoding import JsonValue
from mase.evidence_types import (
    InvalidEvidence,
    VerificationResult,
    evidence_integer,
    evidence_object,
    evidence_text,
)
from mase.schemas import ParticipantMode
from mase.verify.invariants import InvariantChecker
from mase.verify.replay import WorldReplay
from mase.world.state import summary

type ReplayItem = tuple[dict[str, JsonValue], JsonValue]
type Verified = tuple[VerificationResult, dict[str, JsonValue]]


class ReplayListener(Protocol):
    """Check another log in step with the world replay.

    `before` sees the replay state before one event, and `after` sees it
    after that event with the event's derived view content.
    """

    def start(self, frontier: int) -> None: ...

    def before(self, event: dict[str, JsonValue], replay: WorldReplay) -> None: ...

    def after(
        self, event: dict[str, JsonValue], content: JsonValue, replay: WorldReplay
    ) -> None: ...


def verify_events(
    events: Iterator[dict[str, JsonValue]],
    frontier: int,
    listener: ReplayListener | None = None,
) -> Generator[ReplayItem, None, Verified]:
    """Check every event in order and yield it with any derived view content.

    Return the verification counts and a summary of the final world state.
    """
    replay = WorldReplay()
    if listener is not None:
        listener.start(frontier)
    invariants = InvariantChecker()
    last = 0
    accounting: dict[str, JsonValue] | None = None
    for event in events:
        sequence = evidence_integer(event["sequence"])
        # The reader checks that the lines are consecutive; a joined event
        # skips the sequences of its effects parts.
        if sequence <= last:
            raise InvalidEvidence("World events must have increasing sequences.")
        last = sequence
        if listener is not None:
            listener.before(event, replay)
        content = replay.event(event)
        if listener is not None:
            listener.after(event, content, replay)
        invariants.event(event)
        if event["kind"] == "provider.frontier":
            accounting = evidence_object(event["payload"])
        yield event, content
    if last != frontier:
        raise InvalidEvidence("World log length differs from its frontier.")
    spec = replay.spec
    if spec is None or replay.state is None:
        raise InvalidEvidence("World log contains no execution.")
    if replay.status != "frozen" or replay.frozen_digest is None:
        raise InvalidEvidence("World log must end in a frozen execution.")
    invariants.finish()
    counts = replay.counts
    required = any(
        item.mode in {ParticipantMode.LIVE, ParticipantMode.CONTROLLED}
        for item in spec.participants
    )
    return (
        VerificationResult(
            execution_id=str(spec.execution_id),
            frontier=frontier,
            resources=len(replay.state.resources),
            messages=replay.message_count,
            views=counts.get("observation.delivered", 0),
            actions=counts.get("action", 0),
            decisions_started=counts.get("decision.started", 0),
            decisions_completed=counts.get("decision.completed", 0),
            decisions_failed=counts.get("decision.failed", 0),
            decisions_unknown=counts.get("decision.unknown", 0),
            decisions_interrupted=counts.get("decision.interrupted", 0),
            accounting_required=required,
            accounting_sequence=0
            if accounting is None
            else evidence_integer(accounting["accounting_sequence"]),
            accounting_hash=None
            if accounting is None
            else evidence_text(accounting["accounting_hash"]),
            rounds_completed=invariants.rounds_completed,
        ),
        summary(replay.state),
    )
