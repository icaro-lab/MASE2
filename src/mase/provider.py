"""Account for model requests in the execution database.

The journal owns the provider tables and the hash-chained accounting log. It
checks admission, budgets and evidence capacity, and records each state
change of each request in the caller's transaction boundary. It never sends a
request. The step executor (`agents/steps.py`) sends requests and reports
their outcomes here.

One record holds one request. The accounting log holds each change of that
record and each request or response body once.
"""

import base64
import hashlib
import json
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from typing import BinaryIO
from uuid import UUID

from mase import openrouter_protocol
from mase.capacity import MAX_EVENT_BYTES
from mase.encoding import JsonValue, canonical_bytes, load_stored, parse_json
from mase.evidence_types import (
    ACCOUNTING_FORMAT,
    ACCOUNTING_FORMAT_VERSION,
    event_line,
)
from mase.payer_schemas import ProviderPayerSpec
from mase.provider_protocol import ProtocolError, response_usage
from mase.provider_schemas import (
    BudgetTotals,
    DispatchRecord,
    ProviderAccount,
    dispatch_id_for,
    unresolved_charge,
    usage_contribution,
)
from mase.provider_types import (
    REFUSED_STATUSES,
    TERMINAL_STATES,
    AccountingCapacityExhausted,
    BudgetExhausted,
    BudgetHeld,
    DispatchState,
    InputLimit,
    OpenRouterTarget,
    ProviderAdmissionClosed,
    ProviderUnavailable,
    ProviderUsage,
    UnknownUsage,
    actual_cost_nanodollars,
    maximum_cost_nanodollars,
)
from mase.schema_types import ActivationId
from mase.schemas import (
    DispatchId,
    ExecutionSpec,
    ParticipantId,
    ParticipantMode,
    ViewId,
)
from mase.state_serialization import read_metadata, read_specification
from mase.storage import Store, StoreUnavailable, event_hash, evidence_capacity

__all__ = [
    "BudgetTotals",
    "DispatchRecord",
    "ProviderAccount",
    "ProviderJournal",
    "ProviderUnavailable",
    "stop_dispatches",
]

MAX_COUNT_RESPONSE_BYTES = 4096
EVENT_OVERHEAD_BYTES = 1024
# A JSON body value of at least this size is logged once as a part. A smaller
# value costs less inline than its reference.
MIN_PART_BYTES = 256
# Each open request keeps journal capacity for its later records and body.
_RECORD_HOLD_BYTES = 4 * 4096


def _counter(connection: sqlite3.Connection, key: str) -> int:
    row = connection.execute(
        "SELECT value FROM metadata WHERE key=?", (key,)
    ).fetchone()
    value = 0 if row is None else load_stored(row[0])
    if type(value) is not int or value < 0:
        raise StoreUnavailable("Stored accounting counter is invalid.")
    return value


def _set_counter(connection: sqlite3.Connection, key: str, value: int) -> None:
    if value < 0:
        raise StoreUnavailable("Accounting counter cannot become negative.")
    connection.execute(
        "INSERT INTO metadata VALUES (?,?) ON CONFLICT(key) DO UPDATE SET "
        "value=excluded.value",
        (key, canonical_bytes(value)),
    )


def _account(connection: sqlite3.Connection, participant: str) -> ProviderAccount:
    row = connection.execute(
        "SELECT configuration FROM provider_accounts WHERE participant_id=?",
        (participant,),
    ).fetchone()
    if row is None:
        raise ProviderUnavailable("Provider account is unavailable.")
    return ProviderAccount.model_validate_json(row[0])


def _hold(account: ProviderAccount) -> int:
    """Return the capacity that an open request keeps for its later records."""
    return 2 * account.target.max_response_bytes + _RECORD_HOLD_BYTES


def _append(
    connection: sqlite3.Connection,
    kind: str,
    payload: dict[str, JsonValue],
    *,
    holds: int = 0,
) -> int:
    """Append one accounting event after checking evidence capacity.

    `holds` is the capacity that a new request keeps for its later records.
    Records of requests that already hold capacity always fit. Return the
    event's sequence.
    """
    world_sequence = connection.execute(
        "SELECT COALESCE(MAX(sequence),0) FROM events"
    ).fetchone()[0]
    body: dict[str, JsonValue] = {
        "world_sequence": world_sequence,
        "at": datetime.now(UTC).isoformat(timespec="milliseconds"),
        **payload,
    }
    encoded = canonical_bytes(body)
    if len(encoded) > MAX_EVENT_BYTES:
        raise ProviderUnavailable("Provider record exceeds the journal byte limit.")
    retained = (
        _counter(connection, "accounting_retained_bytes")
        + len(encoded)
        + EVENT_OVERHEAD_BYTES
    )
    capacity = evidence_capacity(connection)
    if holds and (
        retained + _counter(connection, "accounting_pending_bytes") + holds > capacity
    ):
        raise AccountingCapacityExhausted("Provider evidence capacity is exhausted.")
    if retained > capacity:
        raise StoreUnavailable("Provider evidence capacity was exceeded.")
    previous = connection.execute(
        "SELECT sequence,event_hash FROM accounting_events "
        "ORDER BY sequence DESC LIMIT 1"
    ).fetchone()
    sequence = int(previous[0]) + 1 if previous is not None else 1
    previous_hash = str(previous[1]) if previous is not None else "0" * 64
    connection.execute(
        "INSERT INTO accounting_events VALUES (?,?,?,?,?)",
        (
            sequence,
            kind,
            encoded,
            previous_hash,
            event_hash(sequence, kind, encoded, previous_hash),
        ),
    )
    _set_counter(connection, "accounting_retained_bytes", retained)
    return sequence


def _blob(
    connection: sqlite3.Connection,
    participant: str,
    kind: str,
    body: bytes,
    *,
    holds: int = 0,
) -> str:
    """Store a body once and log it the first time. Return its digest.

    `holds` is the reserve of the request that the body starts, so the
    capacity check counts the body and the reserve together. The log is the
    only copy: the tables `provider_blobs` and `provider_parts` name the event
    that holds each body and each part.
    """
    identity = hashlib.sha256(body).hexdigest()
    exists = connection.execute(
        "SELECT 1 FROM provider_blobs WHERE digest=?", (identity,)
    ).fetchone()
    if exists is None:
        form, new = _form(connection, body)
        sequence = _append(
            connection,
            "blob",
            {
                "blob": {
                    "digest": identity,
                    "participant_id": participant,
                    "kind": kind,
                    **form,
                }
            },
            holds=holds,
        )
        connection.execute(
            "INSERT INTO provider_blobs VALUES (?,?,?,?)",
            (identity, participant, kind, sequence),
        )
        connection.executemany(
            "INSERT INTO provider_parts VALUES (?,?)",
            ((part, sequence) for part in new),
        )
    return identity


def _form(
    connection: sqlite3.Connection, body: bytes
) -> tuple[dict[str, JsonValue], tuple[str, ...]]:
    """Return the logged form of a body and the parts that it adds.

    A body in canonical JSON is kept as JSON. Its large values become parts
    that the log holds once: each `input` item and each other top-level
    value of at least `MIN_PART_BYTES`. The body keeps `null` at each part's
    path and lists the path with the part's digest; `new` holds the parts
    that no earlier body added. Another UTF-8 body is kept as text. When the
    text is a JSON object, such as a provider response, each top-level value
    of at least `MIN_PART_BYTES`, cut from the exact text, becomes a string
    part; `parts` lists the offset in the kept text where each one goes. Any
    other body is kept in base64. No form is larger than the base64 form.
    """
    encoded: dict[str, JsonValue] = {"base64": base64.b64encode(body).decode("ascii")}
    limit = len(canonical_bytes(encoded))
    added: dict[str, JsonValue] = {}
    try:
        value = parse_json(body, max_bytes=max(1, len(body)))
    except ValueError:
        value = None
    if value is not None and canonical_bytes(value) == body:
        form: dict[str, JsonValue] = {"json": value}
        if isinstance(value, dict):
            places: list[JsonValue] = []
            for key in sorted(value):
                item = value[key]
                if key == "input" and isinstance(item, list):
                    for index, entry in enumerate(item):
                        if _part(connection, entry, added, places, [key, index]):
                            item[index] = None
                elif _part(connection, item, added, places, [key]):
                    value[key] = None
            if places:
                form["parts"] = places
            if added:
                form["new"] = added
        if len(canonical_bytes(form)) <= limit:
            return form, tuple(added)
        added = {}
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    if text is not None:
        form = {"text": text}
        pieces: list[str] = []
        places = []
        cursor = kept = 0
        for start, end in _value_spans(text):
            if _part(connection, text[start:end], added, places, kept + start - cursor):
                pieces.append(text[cursor:start])
                kept += start - cursor
                cursor = end
        if places:
            pieces.append(text[cursor:])
            form = {"text": "".join(pieces), "parts": places}
            if added:
                form["new"] = added
        if len(canonical_bytes(form)) <= limit:
            return form, tuple(added)
    return encoded, ()


def _value_spans(text: str) -> list[tuple[int, int]]:
    """Return where each top-level value of a JSON object text starts and ends.

    A provider response keeps its own key order and spacing, so its values
    are cut from the exact text. Any other text gives no spans.
    """
    decoder = json.JSONDecoder()
    spans: list[tuple[int, int]] = []

    def skip(index: int) -> int:
        while index < len(text) and text[index] in " \t\n\r":
            index += 1
        return index

    try:
        index = skip(0)
        if text[index : index + 1] != "{":
            return []
        index = skip(index + 1)
        while text[index : index + 1] != "}":
            key, index = decoder.raw_decode(text, index)
            index = skip(index)
            if not isinstance(key, str) or text[index : index + 1] != ":":
                return []
            start = skip(index + 1)
            _, index = decoder.raw_decode(text, start)
            spans.append((start, index))
            index = skip(index)
            if text[index : index + 1] == ",":
                index = skip(index + 1)
            elif text[index : index + 1] != "}":
                return []
        return spans if skip(index + 1) == len(text) else []
    except ValueError:
        return []


def _part(
    connection: sqlite3.Connection,
    value: JsonValue,
    added: dict[str, JsonValue],
    places: list[JsonValue],
    place: JsonValue,
) -> bool:
    """Record `value` as a part at `place` if it is large enough.

    In a JSON form the place is a path; in a text form it is the offset in
    the kept text where the part's string goes.
    """
    encoded = canonical_bytes(value)
    if len(encoded) < MIN_PART_BYTES:
        return False
    identity = hashlib.sha256(encoded).hexdigest()
    if identity not in added and (
        connection.execute(
            "SELECT 1 FROM provider_parts WHERE digest=?", (identity,)
        ).fetchone()
        is None
    ):
        added[identity] = value
    places.append([place, identity])
    return True


def _logged_blob(connection: sqlite3.Connection, sequence: int) -> dict[str, JsonValue]:
    """Return the body entry of the blob event at `sequence`."""
    row = connection.execute(
        "SELECT payload FROM accounting_events WHERE sequence=?", (sequence,)
    ).fetchone()
    payload = None if row is None else load_stored(row[0])
    blob = payload.get("blob") if isinstance(payload, dict) else None
    if not isinstance(blob, dict):
        raise StoreUnavailable("A retained provider body is absent.")
    return blob


def _put(value: JsonValue, path: JsonValue, part: JsonValue) -> None:
    """Place `part` at `path` inside `value`, where the body keeps `null`."""
    if not isinstance(path, list) or not path:
        raise StoreUnavailable("A retained body part has an invalid path.")
    *parents, last = path
    for step in parents:
        if isinstance(value, dict) and isinstance(step, str) and step in value:
            value = value[step]
        elif isinstance(value, list) and type(step) is int and 0 <= step < len(value):
            value = value[step]
        else:
            raise StoreUnavailable("A retained body part has an invalid path.")
    if isinstance(value, dict) and isinstance(last, str) and value.get(last, 0) is None:
        value[last] = part
    elif (
        isinstance(value, list)
        and type(last) is int
        and 0 <= last < len(value)
        and value[last] is None
    ):
        value[last] = part
    else:
        raise StoreUnavailable("A retained body part has an invalid path.")


def _joined(text: str, located: list[tuple[JsonValue, JsonValue]]) -> str:
    """Insert string parts into kept text at their offsets, in order."""
    pieces: list[str] = []
    cursor = 0
    for offset, part in located:
        if (
            type(offset) is not int
            or not cursor <= offset <= len(text)
            or not isinstance(part, str)
        ):
            raise StoreUnavailable("A retained body part has an invalid place.")
        pieces += [text[cursor:offset], part]
        cursor = offset
    return "".join([*pieces, text[cursor:]])


def _body(connection: sqlite3.Connection, identity: str) -> bytes:
    """Rebuild a retained body from its logged form and check its digest."""
    row = connection.execute(
        "SELECT sequence FROM provider_blobs WHERE digest=?", (identity,)
    ).fetchone()
    if row is None:
        raise StoreUnavailable("A retained provider body is absent.")
    blob = _logged_blob(connection, int(row[0]))
    encoded, text = blob.get("base64"), blob.get("text")
    if isinstance(encoded, str):
        body = base64.b64decode(encoded, validate=True)
    else:
        known, places = blob.get("new", {}), blob.get("parts", [])
        if not isinstance(known, dict) or not isinstance(places, list):
            raise StoreUnavailable("A retained provider body is invalid.")
        located: list[tuple[JsonValue, JsonValue]] = []
        for place in places:
            if not isinstance(place, list) or len(place) != 2:
                raise StoreUnavailable("A retained provider body is invalid.")
            where, part = place
            if not isinstance(part, str):
                raise StoreUnavailable("A retained provider body is invalid.")
            if part not in known:
                found = connection.execute(
                    "SELECT sequence FROM provider_parts WHERE digest=?", (part,)
                ).fetchone()
                added = (
                    None
                    if found is None
                    else _logged_blob(connection, int(found[0])).get("new")
                )
                if not isinstance(added, dict) or part not in added:
                    raise StoreUnavailable("A retained body part is absent.")
                known = {**known, **added}
            located.append((where, known[part]))
        if isinstance(text, str):
            body = _joined(text, located).encode("utf-8")
        else:
            value = blob.get("json")
            for path, part in located:
                _put(value, path, part)
            body = canonical_bytes(value)
    if hashlib.sha256(body).hexdigest() != identity:
        raise StoreUnavailable("A retained provider body differs from its digest.")
    return body


def _record(raw: object) -> DispatchRecord:
    if not isinstance(raw, bytes):
        raise StoreUnavailable("Provider record must use bytes.")
    return DispatchRecord.model_validate_json(raw)


def _load(connection: sqlite3.Connection, dispatch_id: DispatchId) -> DispatchRecord:
    row = connection.execute(
        "SELECT record FROM provider_dispatches WHERE dispatch_id=?",
        (str(dispatch_id),),
    ).fetchone()
    if row is None:
        raise ProviderUnavailable("Provider request is unavailable.")
    return _record(row[0])


_TOTALS = "calls, counts, input_tokens, output_tokens, cost_nanodollars"


def _totals(connection: sqlite3.Connection, participant: str) -> BudgetTotals:
    row = connection.execute(
        f"SELECT {_TOTALS} FROM provider_usage WHERE participant_id=?",
        (participant,),
    ).fetchone()
    return BudgetTotals() if row is None else BudgetTotals(*map(int, row))


def _payer_totals(connection: sqlite3.Connection, payer: str) -> BudgetTotals:
    row = connection.execute(
        f"SELECT {_TOTALS} FROM provider_payer_usage WHERE payer_id=?", (payer,)
    ).fetchone()
    return BudgetTotals() if row is None else BudgetTotals(*map(int, row))


def _holds_capacity(state: DispatchState) -> bool:
    return state is DispatchState.UNKNOWN or state not in TERMINAL_STATES


def _save(
    connection: sqlite3.Connection,
    record: DispatchRecord,
    previous: DispatchRecord | None,
    *,
    holds: int = 0,
) -> DispatchRecord:
    """Store a record change, update totals and holds, and log the change."""
    record = DispatchRecord.model_validate(record)
    connection.execute(
        "INSERT INTO provider_dispatches VALUES (?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(dispatch_id) DO UPDATE SET state=excluded.state, "
        "record=excluded.record, unresolved=excluded.unresolved",
        (
            str(record.dispatch_id),
            str(record.participant_id),
            str(record.view_id),
            record.round,
            record.step,
            record.attempt,
            record.state.value,
            canonical_bytes(record.model_dump(mode="json")),
            # Indexed, so each checkpoint reads only the unresolved requests.
            int(unresolved_charge(record)),
        ),
    )
    before = (0, 0, 0, 0) if previous is None else usage_contribution(previous)
    after = usage_contribution(record)
    counts = int(previous is None and record.state is DispatchState.COUNTING)
    changes = (
        after[0] - before[0],
        counts,
        after[1] - before[1],
        after[2] - before[2],
        after[3] - before[3],
    )
    connection.execute(
        "UPDATE provider_usage SET calls=calls+?, counts=counts+?, "
        "input_tokens=input_tokens+?, output_tokens=output_tokens+?, "
        "cost_nanodollars=cost_nanodollars+? WHERE participant_id=?",
        (*changes, str(record.participant_id)),
    )
    if record.payer_id is not None:
        connection.execute(
            "UPDATE provider_payer_usage SET calls=calls+?, counts=counts+?, "
            "input_tokens=input_tokens+?, output_tokens=output_tokens+?, "
            "cost_nanodollars=cost_nanodollars+? WHERE payer_id=?",
            (*changes, record.payer_id),
        )
    _append(
        connection,
        f"dispatch.{record.state.value}",
        _record_event(record, previous),
        holds=holds,
    )
    was_open = previous is not None and _holds_capacity(previous.state)
    if holds:
        _set_counter(
            connection,
            "accounting_pending_bytes",
            _counter(connection, "accounting_pending_bytes") + holds,
        )
    elif was_open and not _holds_capacity(record.state):
        _set_counter(
            connection,
            "accounting_pending_bytes",
            max(
                0,
                _counter(connection, "accounting_pending_bytes")
                - _hold(_account(connection, str(record.participant_id))),
            ),
        )
    if record.overrun:
        _set_counter(connection, "accounting_overrun", 1)
    return record


def _record_event(
    record: DispatchRecord, previous: DispatchRecord | None
) -> dict[str, JsonValue]:
    """Return the logged form of a record change.

    The first event of a request holds its whole record. Each later event
    holds the request's `dispatch_id` and only the fields that changed.
    """
    current = record.model_dump(mode="json")
    if previous is None:
        return {"record": current}
    before = previous.model_dump(mode="json")
    change: dict[str, JsonValue] = {"dispatch_id": current["dispatch_id"]}
    for name, value in current.items():
        if canonical_bytes(value) != canonical_bytes(before[name]):
            change[name] = value
    return {"change": change}


def _require_admission(
    connection: sqlite3.Connection,
    spec: ExecutionSpec,
    participant: ParticipantId,
    view_id: ViewId,
    round_number: int,
) -> None:
    """Check that a request belongs to a pending decision of the current round."""
    if read_metadata(connection, "status") != "running":
        raise ProviderAdmissionClosed(
            "Start the run before sending a provider request."
        )
    if _counter(connection, "provider_admission_closed"):
        raise ProviderAdmissionClosed("Provider admission is closed for this run.")
    if _counter(connection, "accounting_overrun"):
        raise ProviderAdmissionClosed(
            "Usage exceeded the reservation. MASE cannot send more requests."
        )
    if read_metadata(connection, "round") != round_number:
        raise ProviderUnavailable("Request round differs from the current round.")
    row = connection.execute(
        "SELECT active,pending_reset FROM participants WHERE participant_id=?",
        (str(participant),),
    ).fetchone()
    if row is None or not row["active"] or row["pending_reset"] is not None:
        raise ProviderUnavailable("Participant context is unavailable.")
    decision = connection.execute(
        "SELECT status,view_id FROM decisions WHERE participant_id=? AND round=?",
        (str(participant), round_number),
    ).fetchone()
    if decision is None or decision["status"] != "started":
        raise ProviderUnavailable("Request requires a pending decision.")
    if decision["view_id"] != str(view_id):
        raise ProviderUnavailable("Request view differs from the pending decision.")
    del spec


def _check_budget(
    connection: sqlite3.Connection,
    spec: ExecutionSpec,
    account: ProviderAccount,
    record: DispatchRecord,
) -> None:
    input_tokens = record.input_tokens or 0
    own = _totals(connection, str(account.participant_id))
    budget = account.budget
    if (
        own.calls + 1 > budget.max_calls
        or own.input_tokens + input_tokens > budget.max_input_tokens
        or own.output_tokens + record.reserved_output_tokens > budget.max_output_tokens
        or own.cost_nanodollars + record.reserved_cost_nanodollars
        > budget.max_cost_nanodollars
    ):
        raise BudgetExhausted("Provider budget is exhausted.")
    payer = _payer(spec, account.payer_id)
    if payer is None:
        return
    shared = _payer_totals(connection, payer.payer_id)
    if _fits(shared, payer, record):
        return
    # Requests in flight keep at least their call when they settle and may
    # free the rest. If the request fits under that floor, it can wait.
    floor = shared
    for row in connection.execute(
        "SELECT record FROM provider_dispatches WHERE state IN ('reserved', "
        "'dispatched')"
    ):
        held = DispatchRecord.model_validate_json(row[0])
        if held.payer_id == payer.payer_id:
            _, inputs, outputs, cost = usage_contribution(held)
            floor = replace(
                floor,
                input_tokens=floor.input_tokens - inputs,
                output_tokens=floor.output_tokens - outputs,
                cost_nanodollars=floor.cost_nanodollars - cost,
            )
    if floor != shared and _fits(floor, payer, record):
        raise BudgetHeld("Requests in flight hold the shared provider budget.")
    raise BudgetExhausted("Shared provider budget is exhausted.")


def _fits(
    totals: BudgetTotals, payer: ProviderPayerSpec, record: DispatchRecord
) -> bool:
    """Return whether one more reservation fits a shared budget."""
    return (
        totals.calls + 1 <= payer.max_calls
        and totals.input_tokens + (record.input_tokens or 0) <= payer.max_input_tokens
        and totals.output_tokens + record.reserved_output_tokens
        <= payer.max_output_tokens
        and totals.cost_nanodollars + record.reserved_cost_nanodollars
        <= payer.max_cost_nanodollars
    )


def _payer(spec: ExecutionSpec, payer_id: str | None) -> ProviderPayerSpec | None:
    """Return the declared payer of an account, or None."""
    if payer_id is None:
        return None
    return next(item for item in spec.provider_payers if item.payer_id == payer_id)


def stop_dispatches(
    connection: sqlite3.Connection, reason: str = "operator_stop"
) -> None:
    """Close open requests in the caller's transaction.

    A request that was never sent is cancelled or its count fails. A sent
    request becomes unknown and keeps its reservation.
    """
    for row in connection.execute(
        "SELECT record FROM provider_dispatches WHERE state IN "
        "('counting','counted','reserved','dispatched') ORDER BY rowid"
    ).fetchall():
        record = _record(row[0])
        state = {
            DispatchState.COUNTING: DispatchState.COUNT_FAILED,
            DispatchState.COUNTED: DispatchState.CANCELLED,
            DispatchState.RESERVED: DispatchState.CANCELLED,
            DispatchState.DISPATCHED: DispatchState.UNKNOWN,
        }[record.state]
        _save(
            connection,
            record.model_copy(update={"state": state, "reason": reason}),
            record,
        )


class ProviderJournal:
    """Own provider accounting through the execution's transaction boundary."""

    def __init__(self, store: Store) -> None:
        self._store = store
        self._spec: ExecutionSpec | None = None

    def _specification(self, connection: sqlite3.Connection) -> ExecutionSpec:
        """Return the execution spec. It never changes, so parse it once."""
        if self._spec is None:
            self._spec = read_specification(connection)
        return self._spec

    # Accounts

    def configure(self, account: ProviderAccount) -> None:
        """Bind a provider account to its model participant before the run starts."""
        account = ProviderAccount.model_validate(account).model_copy(deep=True)
        with self._store.transaction() as connection:
            spec = self._specification(connection)
            participant = spec.participant(account.participant_id)
            if participant.mode not in {
                ParticipantMode.LIVE,
                ParticipantMode.CONTROLLED,
            } or (account.budget.execution_id != spec.execution_id):
                raise ProviderUnavailable(
                    "Provider account does not match a model participant."
                )
            payer = spec.payer_for(account.participant_id)
            if (None if payer is None else payer.payer_id) != account.payer_id:
                raise ProviderUnavailable("Provider account differs from its payer.")
            previous = connection.execute(
                "SELECT configuration FROM provider_accounts WHERE participant_id=?",
                (str(account.participant_id),),
            ).fetchone()
            if previous is not None:
                if ProviderAccount.model_validate_json(previous[0]) != account:
                    raise ProviderUnavailable("Provider configuration is immutable.")
                return
            if read_metadata(connection, "status") != "ready":
                raise ProviderUnavailable(
                    "Provider configuration requires a ready execution."
                )
            connection.execute(
                "INSERT INTO provider_accounts VALUES (?,?)",
                (
                    str(account.participant_id),
                    canonical_bytes(account.model_dump(mode="json")),
                ),
            )
            connection.execute(
                "INSERT INTO provider_usage VALUES (?,0,0,0,0,0)",
                (str(account.participant_id),),
            )
            if account.payer_id is not None:
                connection.execute(
                    "INSERT INTO provider_payer_usage VALUES (?,0,0,0,0,0) "
                    "ON CONFLICT(payer_id) DO NOTHING",
                    (account.payer_id,),
                )
            _append(
                connection,
                "account.configured",
                {"account": account.model_dump(mode="json")},
            )

    def account(self, participant: ParticipantId) -> ProviderAccount:
        with self._store.transaction() as connection:
            return _account(connection, str(participant))

    # Reading

    def get(self, dispatch_id: DispatchId) -> DispatchRecord | None:
        with self._store.transaction() as connection:
            row = connection.execute(
                "SELECT record FROM provider_dispatches WHERE dispatch_id=?",
                (str(dispatch_id),),
            ).fetchone()
            return None if row is None else _record(row[0])

    def request(self, record: DispatchRecord) -> bytes:
        with self._store.transaction() as connection:
            return _body(connection, record.request_digest)

    def response(self, record: DispatchRecord) -> bytes | None:
        if record.response_digest is None:
            return None
        with self._store.transaction() as connection:
            return _body(connection, record.response_digest)

    def totals(self, participant: ParticipantId) -> BudgetTotals:
        with self._store.transaction() as connection:
            return _totals(connection, str(participant))

    def attempts(
        self, participant: ParticipantId, round_number: int, step: int
    ) -> tuple[DispatchRecord, ...]:
        """Return the retained attempts of one step, in attempt order."""
        with self._store.transaction() as connection:
            return tuple(
                _record(row[0])
                for row in connection.execute(
                    "SELECT record FROM provider_dispatches WHERE participant_id=? "
                    "AND round=? AND step=? ORDER BY attempt",
                    (str(participant), round_number, step),
                )
            )

    def records(self) -> Iterator[DispatchRecord]:
        with self._store.transaction() as connection:
            rows = connection.execute(
                "SELECT record FROM provider_dispatches ORDER BY rowid"
            ).fetchall()
        for row in rows:
            yield _record(row[0])

    # State changes

    def begin(
        self,
        participant: ParticipantId,
        view_id: ViewId,
        round_number: int,
        step: int,
        attempt: int,
        request: bytes,
        *,
        input_tokens: int | None = None,
    ) -> DispatchRecord:
        """Retain a request before any byte of it can leave.

        Give `input_tokens` when the count is already known: a byte bound, or
        the count of an earlier attempt with the same bytes. Otherwise the
        record waits for a provider count.
        """
        with self._store.transaction() as connection:
            spec = self._specification(connection)
            _require_admission(connection, spec, participant, view_id, round_number)
            account = _account(connection, str(participant))
            dispatch_id = dispatch_id_for(
                spec.execution_id, participant, round_number, step, attempt
            )
            existing = connection.execute(
                "SELECT record FROM provider_dispatches WHERE dispatch_id=?",
                (str(dispatch_id),),
            ).fetchone()
            if existing is not None:
                raise ProviderUnavailable("Request identity already has a record.")
            if len(request) > account.target.max_request_bytes:
                raise InputLimit("Provider request exceeds the byte limit.")
            byte_bound = isinstance(account.target, OpenRouterTarget)
            if byte_bound and input_tokens is None:
                input_tokens = openrouter_protocol.input_token_bound(request)
            if (
                input_tokens is not None
                and input_tokens > account.target.max_input_tokens
            ):
                raise InputLimit("Request input exceeds the target limit.")
            if input_tokens is None:
                used = _totals(connection, str(participant))
                if used.counts >= account.budget.max_calls:
                    raise BudgetExhausted("Token count limit reached.")
                payer = _payer(spec, account.payer_id)
                if (
                    payer is not None
                    and _payer_totals(connection, payer.payer_id).counts
                    >= payer.max_preflights
                ):
                    raise BudgetExhausted("Shared token count limit reached.")
            activation = connection.execute(
                "SELECT activation_id FROM participants WHERE participant_id=?",
                (str(participant),),
            ).fetchone()[0]
            record = DispatchRecord(
                dispatch_id=dispatch_id,
                execution_id=spec.execution_id,
                participant_id=participant,
                view_id=view_id,
                round=round_number,
                step=step,
                attempt=attempt,
                payer_id=account.payer_id,
                activation_id=None
                if activation is None
                else ActivationId(UUID(str(activation))),
                count_method="byte_bound" if byte_bound else "provider",
                state=DispatchState.COUNTED
                if input_tokens is not None
                else DispatchState.COUNTING,
                request_digest=_blob(
                    connection,
                    str(participant),
                    "request",
                    request,
                    holds=_hold(account),
                ),
                request_bytes=len(request),
                input_tokens=input_tokens,
            )
            return _save(connection, record, None, holds=_hold(account))

    def counted(
        self,
        dispatch_id: DispatchId,
        body: bytes,
        *,
        status_code: int,
    ) -> DispatchRecord:
        """Retain a count response. Only a complete HTTP 200 count authorizes."""
        with self._store.transaction() as connection:
            record = _load(connection, dispatch_id)
            if (
                record.state is DispatchState.COUNT_FAILED
                and record.reason == "operator_stop"
            ):
                return record
            if record.state is not DispatchState.COUNTING:
                raise ProviderUnavailable("Request is not waiting for a count.")
            account = _account(connection, str(record.participant_id))
            count: int | None = None
            reason: str | None = None
            if status_code != 200:
                reason = "count_http_status"
            elif len(body) > MAX_COUNT_RESPONSE_BYTES:
                reason = "count_response_limit"
            else:
                try:
                    value = parse_json(body, max_bytes=MAX_COUNT_RESPONSE_BYTES)
                except ValueError:
                    value = None
                raw = value.get("input_tokens") if isinstance(value, dict) else None
                if (
                    not isinstance(value, dict)
                    or value.get("object") != "response.input_tokens"
                    or type(raw) is not int
                ):
                    reason = "invalid_count_response"
                elif not 0 <= raw <= account.target.max_input_tokens:
                    reason = "input_limit"
                else:
                    count = raw
            updated = record.model_copy(
                update={
                    "state": DispatchState.COUNTED
                    if count is not None
                    else DispatchState.COUNT_FAILED,
                    "input_tokens": count,
                    "count_status": status_code,
                    "reason": reason,
                }
            )
            return _save(connection, updated, record)

    def count_failed(self, dispatch_id: DispatchId, reason: str) -> DispatchRecord:
        with self._store.transaction() as connection:
            record = _load(connection, dispatch_id)
            if (
                record.state is DispatchState.COUNT_FAILED
                and record.reason == "operator_stop"
            ):
                return record
            if record.state is not DispatchState.COUNTING:
                raise ProviderUnavailable("Request is not waiting for a count.")
            return _save(
                connection,
                record.model_copy(
                    update={"state": DispatchState.COUNT_FAILED, "reason": reason}
                ),
                record,
            )

    def reserve(self, dispatch_id: DispatchId) -> DispatchRecord:
        """Reserve the largest charge of a counted request within all budgets."""
        with self._store.transaction() as connection:
            spec = self._specification(connection)
            record = _load(connection, dispatch_id)
            if (
                record.state is DispatchState.CANCELLED
                and record.reason == "operator_stop"
            ):
                raise ProviderAdmissionClosed("The operator stopped this request.")
            if record.state is not DispatchState.COUNTED or record.input_tokens is None:
                raise ProviderUnavailable("Only a counted request can be reserved.")
            _require_admission(
                connection, spec, record.participant_id, record.view_id, record.round
            )
            account = _account(connection, str(record.participant_id))
            updated = record.model_copy(
                update={
                    "state": DispatchState.RESERVED,
                    "reserved_output_tokens": account.target.max_output_tokens,
                    "reserved_cost_nanodollars": maximum_cost_nanodollars(
                        account.price,
                        input_tokens=record.input_tokens,
                        output_tokens=account.target.max_output_tokens,
                    ),
                }
            )
            _check_budget(connection, spec, account, updated)
            return _save(connection, updated, record)

    def admit(self, dispatch_id: DispatchId, request: bytes) -> None:
        """Mark a reserved request as sent.

        `request` is the body that the caller sends. It must be the body that
        `begin` retained, so the log holds exactly what leaves.
        """
        with self._store.transaction() as connection:
            spec = self._specification(connection)
            record = _load(connection, dispatch_id)
            if (
                record.state is DispatchState.CANCELLED
                and record.reason == "operator_stop"
            ):
                raise ProviderAdmissionClosed("The operator stopped this request.")
            if record.state is not DispatchState.RESERVED:
                raise ProviderUnavailable("Only a reserved request can be sent.")
            _require_admission(
                connection, spec, record.participant_id, record.view_id, record.round
            )
            if hashlib.sha256(request).hexdigest() != record.request_digest:
                raise ProviderUnavailable(
                    "Request bytes differ from the retained body."
                )
            _save(
                connection,
                record.model_copy(update={"state": DispatchState.DISPATCHED}),
                record,
            )

    def complete(
        self,
        dispatch_id: DispatchId,
        body: bytes,
        *,
        status_code: int,
        request_id: str | None,
        usage: ProviderUsage | None,
        duration_ms: float | None = None,
        usage_evidence: str | None = None,
        reconcile: bool = False,
    ) -> DispatchRecord:
        """Retain a complete response.

        HTTP 200 completes the request. Other statuses reject its decision
        input. A refusal (`REFUSED_STATUSES`) without usage costs nothing.
        Otherwise missing billing evidence retains the reservation.
        """
        if usage is not None:
            usage = usage.model_copy(deep=True)
        with self._store.transaction() as connection:
            record = _load(connection, dispatch_id)
            allowed = {DispatchState.DISPATCHED}
            if (
                record.state is DispatchState.UNKNOWN
                and record.reason == "operator_stop"
            ):
                # A local stop closes decisions while an already sent request drains.
                allowed.add(DispatchState.UNKNOWN)
            if reconcile:
                allowed = {
                    DispatchState.UNKNOWN,
                    DispatchState.COMPLETED,
                    DispatchState.REJECTED,
                }
            if record.state not in allowed:
                raise ProviderUnavailable(
                    "Request state does not permit this response."
                )
            if record.state is DispatchState.UNKNOWN:
                if (
                    record.http_status is not None and record.http_status != status_code
                ) or (
                    record.provider_request_id is not None
                    and record.provider_request_id != request_id
                ):
                    raise ProviderUnavailable("Known response identity cannot change.")
                if record.response_digest is not None and not body.startswith(
                    _body(connection, record.response_digest)
                ):
                    raise ProviderUnavailable(
                        "Recovered response differs from its retained prefix."
                    )
            if record.response_complete:
                if (
                    record.response_digest != hashlib.sha256(body).hexdigest()
                    or record.http_status != status_code
                    or record.provider_request_id != request_id
                ):
                    raise ProviderUnavailable("A known response cannot change.")
                if record.usage is not None:
                    if usage is None or type(usage) is not type(record.usage):
                        raise ProviderUnavailable("Known usage cannot be removed.")
                    for name, value in record.usage.model_dump().items():
                        if value is not None and getattr(usage, name) != value:
                            raise ProviderUnavailable("Known usage cannot change.")
                if usage == record.usage:
                    return record
            if usage_evidence is not None and not reconcile:
                raise ProviderUnavailable("Usage evidence requires reconciliation.")
            account = _account(connection, str(record.participant_id))
            if len(body) > account.target.max_response_bytes:
                raise ProviderUnavailable("Provider response exceeds the byte limit.")
            try:
                observed = (
                    response_usage(body, account.target) if status_code == 200 else None
                )
            except ProtocolError:
                observed = None
            if usage != observed:
                if not reconcile or not usage_evidence or usage is None:
                    raise ProviderUnavailable(
                        "Usage differs from the retained response."
                    )
                if observed is not None and (
                    type(observed) is not type(usage)
                    or any(
                        value is not None and getattr(usage, name) != value
                        for name, value in observed.model_dump().items()
                    )
                ):
                    raise ProviderUnavailable(
                        "Usage evidence conflicts with the response."
                    )
            identity = _blob(connection, str(record.participant_id), "response", body)
            update: dict[str, object] = {
                "http_status": status_code,
                "duration_ms": record.duration_ms if reconcile else duration_ms,
                "usage_evidence": usage_evidence,
                "provider_request_id": request_id,
                "response_digest": identity,
                "response_bytes": len(body),
                "response_complete": True,
            }
            cost: int | None = None
            overrun = False
            mismatch = False
            if usage is not None:
                try:
                    cost = actual_cost_nanodollars(account.price, usage)
                except UnknownUsage:
                    pass
                except ValueError:
                    overrun = True
                input_tokens = record.input_tokens or 0
                # An overrun is use above the reservation: spending may then
                # exceed the budget, so it closes admission. Reported input
                # below a native count stays inside the reservation; it is
                # kept as a count mismatch and admission stays open.
                overrun = overrun or (
                    usage.input_tokens > input_tokens
                    or usage.output_tokens > record.reserved_output_tokens
                    or (cost is not None and cost > record.reserved_cost_nanodollars)
                )
                mismatch = (
                    status_code == 200
                    and record.count_method != "byte_bound"
                    and usage.input_tokens != input_tokens
                )
            elif status_code in REFUSED_STATUSES:
                cost = 0
            update |= {
                "state": DispatchState.COMPLETED
                if status_code == 200
                else DispatchState.REJECTED,
                "usage": usage,
                "cost_nanodollars": cost,
                "overrun": overrun,
                "reason": f"http_{status_code}"
                if status_code != 200
                else "usage_overrun"
                if overrun
                else "count_mismatch"
                if mismatch
                else None,
            }
            return _save(connection, record.model_copy(update=update), record)

    def unknown(
        self,
        dispatch_id: DispatchId,
        reason: str,
        *,
        status_code: int | None = None,
        request_id: str | None = None,
        partial: bytes = b"",
    ) -> DispatchRecord:
        """Keep the reservation of a sent request whose outcome is not known."""
        with self._store.transaction() as connection:
            record = _load(connection, dispatch_id)
            if record.state is DispatchState.UNKNOWN:
                if record.reason != "operator_stop" or (
                    not partial and status_code is None and request_id is None
                ):
                    return record
                if record.response_digest is not None and not partial.startswith(
                    _body(connection, record.response_digest)
                ):
                    raise ProviderUnavailable(
                        "Partial response changed its retained prefix."
                    )
            elif record.state is not DispatchState.DISPATCHED:
                raise ProviderUnavailable("Only a sent request can become unknown.")
            if (
                len(partial)
                > _account(
                    connection, str(record.participant_id)
                ).target.max_response_bytes
            ):
                raise ProviderUnavailable("Partial response exceeds the byte limit.")
            update: dict[str, object] = {
                "state": DispatchState.UNKNOWN,
                "reason": reason,
                "http_status": status_code,
                "provider_request_id": request_id,
                "response_bytes": len(partial),
            }
            if partial:
                update["response_digest"] = _blob(
                    connection, str(record.participant_id), "response", partial
                )
            return _save(connection, record.model_copy(update=update), record)

    def cancel(self, dispatch_id: DispatchId, reason: str) -> DispatchRecord:
        """Release a request that was never sent."""
        with self._store.transaction() as connection:
            record = _load(connection, dispatch_id)
            if record.state in {DispatchState.CANCELLED, DispatchState.COUNT_FAILED}:
                return record
            if record.state not in {
                DispatchState.COUNTED,
                DispatchState.RESERVED,
                DispatchState.COUNTING,
            }:
                raise ProviderUnavailable("A sent request cannot be cancelled.")
            state = (
                DispatchState.COUNT_FAILED
                if record.state is DispatchState.COUNTING
                else DispatchState.CANCELLED
            )
            return _save(
                connection,
                record.model_copy(update={"state": state, "reason": reason}),
                record,
            )

    def not_sent(
        self, dispatch_id: DispatchId, *, budget_paused: bool = False
    ) -> DispatchRecord:
        """Release a request when the transport confirms that no bytes left."""
        with self._store.transaction() as connection:
            record = _load(connection, dispatch_id)
            if record.state is not DispatchState.DISPATCHED and not (
                record.state is DispatchState.UNKNOWN
                and record.reason == "operator_stop"
                and record.response_digest is None
                and record.http_status is None
            ):
                raise ProviderUnavailable("Only a sent request can be released.")
            return _save(
                connection,
                record.model_copy(
                    update={
                        "state": DispatchState.CANCELLED,
                        "reason": "budget_paused" if budget_paused else "not_sent",
                    }
                ),
                record,
            )

    def recover(self) -> tuple[DispatchRecord, ...]:
        """Close requests left open by a crash. Return the unknown ones."""
        with self._store.transaction() as connection:
            stop_dispatches(connection, "restart")
            return tuple(
                _record(row[0])
                for row in connection.execute(
                    "SELECT record FROM provider_dispatches WHERE state='unknown' "
                    "ORDER BY rowid"
                )
            )

    def check_count_admission(self, dispatch_id: DispatchId) -> None:
        """Check again whether the token count request can start."""
        with self._store.transaction() as connection:
            record = _load(connection, dispatch_id)
            _require_admission(
                connection,
                self._specification(connection),
                record.participant_id,
                record.view_id,
                record.round,
            )

    def overrun(self) -> bool:
        """Return whether a response used more than its reservation."""
        with self._store.transaction() as connection:
            return bool(_counter(connection, "accounting_overrun"))

    def close_admission(self) -> None:
        """Refuse new requests for the rest of the run. Sent requests finish."""
        with self._store.transaction() as connection:
            _set_counter(connection, "provider_admission_closed", 1)

    # Export

    def export_accounting(self, destination: BinaryIO) -> str | None:
        """Stream the accounting log of a frozen world. Return its digest."""
        with self._store.transaction() as connection:
            if read_metadata(connection, "status") != "frozen":
                raise ProviderUnavailable("Accounting export requires a frozen world.")
            spec = self._specification(connection)
            world = connection.execute(
                "SELECT sequence,event_hash FROM events ORDER BY sequence DESC LIMIT 1"
            ).fetchone()
            final = connection.execute(
                "SELECT sequence,event_hash FROM accounting_events "
                "ORDER BY sequence DESC LIMIT 1"
            ).fetchone()
            if final is None:
                return None
            header: dict[str, JsonValue] = {
                "execution_id": str(spec.execution_id),
                "format": ACCOUNTING_FORMAT,
                "frontier": int(final[0]),
                "version": ACCOUNTING_FORMAT_VERSION,
                "world_digest": str(world[1]),
                "world_frontier": int(world[0]),
            }
            destination.write(canonical_bytes(header) + b"\n")
            for row in connection.execute(
                "SELECT * FROM accounting_events ORDER BY sequence"
            ):
                destination.write(event_line(dict(row)))
            return str(final[1])
