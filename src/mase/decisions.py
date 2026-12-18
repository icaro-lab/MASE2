"""Record policy decisions separately from view delivery and world effects.

The events table is the authoritative history. The decisions table is an
indexed copy of each participant's decision in a round, written in the same
transaction as its event.
"""

import sqlite3
from typing import Literal

from mase.capacity import MAX_EVENT_BYTES
from mase.encoding import JsonValue, canonical_bytes, digest, load_stored
from mase.schemas import Action, ExecutionId
from mase.storage import StoreUnavailable, append_event

TERMINAL = ("completed", "failed", "unknown")


class DecisionUnavailable(ValueError):
    """Report a decision that cannot proceed in its current state."""


def _proposals(raw: object) -> list[dict[str, JsonValue]]:
    if not isinstance(raw, bytes):
        raise StoreUnavailable("Decision actions must use bytes.")
    value = load_stored(raw)
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise StoreUnavailable("Decision actions must be an array of objects.")
    return [item for item in value if isinstance(item, dict)]


def _row(
    connection: sqlite3.Connection, participant: str, round_number: int
) -> sqlite3.Row | None:
    return connection.execute(
        "SELECT * FROM decisions WHERE participant_id=? AND round=?",
        (participant, round_number),
    ).fetchone()


def _saved(connection: sqlite3.Connection, participant: str, action_id: object) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM actions WHERE participant_id=? AND action_id=?",
            (participant, action_id),
        ).fetchone()
        is not None
    )


def begin(
    connection: sqlite3.Connection,
    participant: str,
    view_id: str,
    round_number: int,
) -> int:
    if (
        connection.execute(
            "SELECT 1 FROM actions WHERE round=? LIMIT 1", (round_number,)
        ).fetchone()
        is not None
    ):
        raise DecisionUnavailable("Decision collection must precede round effects.")
    row = connection.execute(
        "SELECT round FROM views WHERE view_id=? AND participant_id=?",
        (view_id, participant),
    ).fetchone()
    if row is None:
        raise DecisionUnavailable("Decision requires a delivered view.")
    if row["round"] != round_number:
        raise DecisionUnavailable("View belongs to another round.")
    if _row(connection, participant, round_number) is not None:
        raise DecisionUnavailable("A decision is already recorded for this round.")
    sequence = append_event(
        connection,
        "decision.started",
        {"participant_id": participant, "view_id": view_id, "round": round_number},
    )
    connection.execute(
        "INSERT INTO decisions VALUES (?, ?, ?, 'started', ?, NULL, NULL)",
        (participant, round_number, view_id, sequence),
    )
    return sequence


def record_plan(
    connection: sqlite3.Connection,
    participant: str,
    view_id: str,
    round_number: int,
    plan: JsonValue,
    controller_digest: str,
) -> None:
    """Log the plan of a pending controlled decision, once, before any request."""
    _pending(connection, participant, view_id, round_number)
    if load_plan(connection, participant, round_number) is not None:
        raise DecisionUnavailable("A decision has one plan.")
    append_event(
        connection,
        "decision.planned",
        {
            "participant_id": participant,
            "view_id": view_id,
            "round": round_number,
            "controller_digest": controller_digest,
            "plan": plan,
        },
    )
    connection.execute(
        "UPDATE decisions SET plan=? WHERE participant_id=? AND round=?",
        (canonical_bytes(plan), participant, round_number),
    )


def load_plan(
    connection: sqlite3.Connection, participant: str, round_number: int
) -> JsonValue:
    """Return the logged plan of a participant's decision in a round, or None."""
    row = _row(connection, participant, round_number)
    return None if row is None or row["plan"] is None else load_stored(row["plan"])


def _pending(
    connection: sqlite3.Connection, participant: str, view_id: str, round_number: int
) -> None:
    previous = _row(connection, participant, round_number)
    if previous is None or previous["status"] != "started":
        raise DecisionUnavailable("Decision has no pending start.")
    if previous["view_id"] != view_id:
        raise DecisionUnavailable("Decision view differs from its start.")


def complete(
    connection: sqlite3.Connection,
    participant: str,
    view_id: str,
    round_number: int,
    execution_id: ExecutionId,
    actions: tuple[Action, ...],
    max_actions: int,
    *,
    detail: dict[str, JsonValue] | None = None,
    status: Literal["completed", "failed", "unknown"] = "completed",
    reason: str | None = None,
    effects: list[JsonValue] | None = None,
) -> int:
    """Record the ordered actions of a decision that ended.

    A failed or unknown decision keeps the actions that its turn accepted
    before the failure. `detail` holds evidence about the turn: steps, reads,
    refused calls, dispatches, or a controlled plan. `effects` holds the
    notices that the event issues.
    """
    _pending(connection, participant, view_id, round_number)
    if (status == "completed") != (reason is None):
        raise DecisionUnavailable("Only a failed or unknown decision has a reason.")
    if len(actions) > max_actions:
        raise DecisionUnavailable("Decision has too many actions.")
    proposals: list[JsonValue] = []
    identities: dict[str, str] = {}
    for candidate in actions:
        action = Action.model_validate(candidate).model_copy(deep=True)
        if str(action.participant_id) != participant or (
            action.execution_id != execution_id
        ):
            raise DecisionUnavailable("Decision action identity is invalid.")
        action_digest = digest(action.model_dump(mode="json"))
        identifier = str(action.action_id)
        if identifier in identities and identities[identifier] != action_digest:
            raise DecisionUnavailable("Action identity has conflicting proposals.")
        saved = connection.execute(
            "SELECT request_digest FROM actions WHERE participant_id=? AND action_id=?",
            (participant, identifier),
        ).fetchone()
        if saved is not None and saved[0] != action_digest:
            raise DecisionUnavailable("Action identity has different retained content.")
        identities[identifier] = action_digest
        proposals.append(action.model_dump(mode="json"))
    payload: dict[str, JsonValue] = {
        "participant_id": participant,
        "view_id": view_id,
        "round": round_number,
        "actions": proposals,
        **({} if reason is None else {"reason": reason}),
        **(detail or {}),
    }
    if effects:
        payload["effects"] = effects
    if len(canonical_bytes(payload)) > MAX_EVENT_BYTES:
        raise DecisionUnavailable("Decision exceeds the evidence byte limit.")
    sequence = append_event(connection, f"decision.{status}", payload)
    connection.execute(
        "UPDATE decisions SET status=?, sequence=?, actions=? "
        "WHERE participant_id=? AND round=?",
        (status, sequence, canonical_bytes(proposals), participant, round_number),
    )
    return sequence


def failure_reasons(connection: sqlite3.Connection) -> tuple[str, ...]:
    """Return the reason codes of failed and unknown decisions, in log order."""
    reasons: list[str] = []
    for row in connection.execute(
        "SELECT e.payload FROM decisions d JOIN events e ON e.sequence=d.sequence "
        "WHERE d.status IN ('failed', 'unknown') ORDER BY d.sequence"
    ):
        payload = load_stored(row[0])
        if not isinstance(payload, dict) or not isinstance(payload.get("reason"), str):
            raise StoreUnavailable("A failed decision has no reason.")
        reasons.append(str(payload["reason"]))
    return tuple(reasons)


def interrupt_pending(
    connection: sqlite3.Connection, round_number: int, reason: str
) -> None:
    for row in connection.execute(
        "SELECT participant_id,view_id FROM decisions "
        "WHERE round=? AND status='started' ORDER BY sequence",
        (round_number,),
    ).fetchall():
        sequence = append_event(
            connection,
            "decision.interrupted",
            {
                "participant_id": row["participant_id"],
                "view_id": row["view_id"],
                "round": round_number,
                "reason": reason,
            },
        )
        connection.execute(
            "UPDATE decisions SET status='interrupted', sequence=? "
            "WHERE participant_id=? AND round=?",
            (sequence, row["participant_id"], round_number),
        )


def _counts(connection: sqlite3.Connection, round_number: int) -> dict[str, int]:
    return {
        str(row[0]): int(row[1])
        for row in connection.execute(
            "SELECT status,COUNT(*) FROM decisions WHERE round=? GROUP BY status",
            (round_number,),
        )
    }


def require_batches_ready(
    connection: sqlite3.Connection, round_number: int, participant_count: int
) -> None:
    counts = _counts(connection, round_number)
    if sum(counts.get(status, 0) for status in TERMINAL) != participant_count:
        raise DecisionUnavailable("All participant decisions must end before effects.")


def _effect_start(connection: sqlite3.Connection, round_number: int) -> int:
    row = connection.execute(
        "SELECT value FROM metadata WHERE key='effect_cursor'"
    ).fetchone()
    cursor = None if row is None else load_stored(row[0])
    if (
        isinstance(cursor, list)
        and len(cursor) == 2
        and cursor[0] == round_number
        and type(cursor[1]) is int
    ):
        return cursor[1]
    return 0


def cause(
    connection: sqlite3.Connection,
    action: Action,
    round_number: int,
    order: tuple[str, ...],
) -> tuple[int, ...]:
    """Return the decision that declares this action as the next ordered effect.

    Effects follow the recorded round order, then proposal order. Proposals
    whose action identity already has a result are skipped. A stored cursor
    skips participants whose proposals all have results.
    """
    require_batches_ready(connection, round_number, len(order))
    own = _row(connection, str(action.participant_id), round_number)
    if own is None:
        return ()
    if own["status"] not in TERMINAL:
        raise DecisionUnavailable("Decision has no admitted action batch.")
    encoded = canonical_bytes(action.model_dump(mode="json"))
    for index in range(_effect_start(connection, round_number), len(order)):
        participant = order[index]
        decided = _row(connection, participant, round_number)
        if decided is None or decided["status"] not in TERMINAL:
            raise DecisionUnavailable("Participant has no finished decision.")
        for proposal in _proposals(decided["actions"]):
            if _saved(connection, participant, proposal.get("action_id")):
                continue
            if canonical_bytes(proposal) != encoded:
                raise DecisionUnavailable("Action is outside the recorded order.")
            connection.execute(
                "INSERT INTO metadata VALUES ('effect_cursor', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (canonical_bytes([round_number, index]),),
            )
            return (int(decided["sequence"]),)
    raise DecisionUnavailable("Action is absent from the admitted batches.")


def require_settled(
    connection: sqlite3.Connection, round_number: int, participant_count: int
) -> None:
    require_batches_ready(connection, round_number, participant_count)
    counts = _counts(connection, round_number)
    if counts.get("started", 0):
        raise DecisionUnavailable("A policy decision is still pending.")
    if counts.get("interrupted", 0):
        raise DecisionUnavailable("The round contains an interrupted decision.")
    for row in connection.execute(
        "SELECT participant_id,actions FROM decisions "
        "WHERE round=? AND status IN ('completed','failed','unknown')",
        (round_number,),
    ).fetchall():
        for proposal in _proposals(row["actions"]):
            if not _saved(connection, row["participant_id"], proposal.get("action_id")):
                raise DecisionUnavailable("A proposal has no result.")


def status(
    connection: sqlite3.Connection, participant: str, round_number: int
) -> str | None:
    """Return the decision status of a participant in a round, or None."""
    row = _row(connection, participant, round_number)
    return None if row is None else str(row["status"])
