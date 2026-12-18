"""Verify an accounting log against its verified world log.

The checks are:

- the log is complete, canonical and hash chained, and it binds the world;
- each request follows the dispatch state machine, keeps its identity, has
  its derived ID, and stays within participant and payer budgets when it is
  reserved; an unknown request keeps its reservation;
- I-15: each model decision lists its requests in step and attempt order, and
  its actions are exactly the calls that the turn accepted;
- a complete response precedes another attempt only when it held no usable
  output (no call or text in a first step; no valid answer from a controlled
  writer), within the retained limits, and a first response without output
  ends the turn as `no_output`;
- I-13 and I-14: each request is rebuilt from the world log and the retained
  responses, byte for byte; independent structural checks confirm the window,
  whole turns, and paired tool calls, and that a world with `view.words` or
  `view.show_rounds=False` shows no MASE word that it renames and no round;
- I-7 for reads: each read had an active read right at the round cut and
  returned the current version.

The sections of this module own these checks:

- `_Journal`: the dispatch state machine, reservations, charges, overruns
  and count mismatches, and participant and payer budgets;
- `_Admission`: requests start only while their decision is open;
- `_Turns`: decisions, call dispositions (accepted, read, refused with its
  reason and detail, a repeated call ID, unfinished), turn endings, and the
  exact rebuild of each request.

`LedgerCheck` runs the `_Journal` and `_Admission` checks without a replay of
the world rules, so a build that reads the formats can check them.

These checks mirror runtime rules with their own code. A test for each rule
shows that the runtime and this module agree.
"""

import base64
import hashlib
import json
import re
from collections import OrderedDict, defaultdict
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import BinaryIO, Literal, overload
from uuid import UUID

from mase.agents.controlled_protocol import RenderPlan, policy_instructions
from mase.agents.controlled_protocol import build_request as build_controlled_request
from mase.agents.definitions import (
    ControlledTextPolicyDefinition,
    LivePolicyDefinition,
)
from mase.agents.requests import (
    CallRecord,
    HistoryTurn,
    StepPart,
    accepted_calls,
    step_part,
    turn_input,
    window,
)
from mase.checkpoint_types import RunnerCheckpoint
from mase.encoding import (
    InvalidJSON,
    JsonValue,
    canonical_bytes,
    load_stored,
    parse_json,
)
from mase.evidence import (
    LogReading,
    LogSnapshot,
    Observer,
    VerifiedWorld,
    WorldSource,
    checked_events,
    copied_identity,
    parse_line,
    read_located,
    verify_world,
    write_verified,
)
from mase.evidence_types import (
    ACCOUNTING_FORMAT,
    ACCOUNTING_FORMAT_VERSION,
    InvalidEvidence,
    evidence_array,
    evidence_integer,
    evidence_model,
    evidence_object,
    evidence_text,
)
from mase.provider_errors import ProtocolCode, http_error
from mase.provider_protocol import (
    ProtocolError,
    build_request,
    parse_response,
    response_usage,
)
from mase.provider_schemas import (
    DispatchRecord,
    ProviderAccount,
    dispatch_id_for,
    usage_contribution,
)
from mase.provider_types import (
    TERMINAL_STATES,
    DispatchState,
    ProviderTarget,
    UnknownUsage,
    actual_cost_nanodollars,
    maximum_cost_nanodollars,
)
from mase.schemas import (
    DeliveredView,
    ExecutionSpec,
    ParticipantId,
    ParticipantMode,
    ViewId,
    ViewRecord,
)
from mase.verify.invariants import InvariantViolation
from mase.verify.replay import WorldReplay
from mase.view.model import View
from mase.view.primer import instructions as full_instructions
from mase.view.primer import primer_text
from mase.view.render import render_current, render_history
from mase.view.tools import (
    CHECK_REASONS,
    CheckRefusal,
    Proposal,
    Read,
    Refusal,
    ToolSet,
    check_call,
    decode_call,
    step_tools,
    tool_set,
)
from mase.world.access import READ, RowStatus
from mase.world.actions import BUILTIN, RESERVED_NAMES

type Source = Path | bytes

_NEXT: dict[DispatchState | None, frozenset[DispatchState]] = {
    None: frozenset({DispatchState.COUNTING, DispatchState.COUNTED}),
    DispatchState.UNKNOWN: frozenset(
        {
            DispatchState.COMPLETED,
            DispatchState.REJECTED,
            DispatchState.UNKNOWN,
            DispatchState.CANCELLED,
        }
    ),
    DispatchState.COMPLETED: frozenset({DispatchState.COMPLETED}),
    DispatchState.REJECTED: frozenset({DispatchState.REJECTED}),
    DispatchState.COUNTING: frozenset(
        {DispatchState.COUNTED, DispatchState.COUNT_FAILED}
    ),
    DispatchState.COUNTED: frozenset({DispatchState.RESERVED, DispatchState.CANCELLED}),
    DispatchState.RESERVED: frozenset(
        {DispatchState.DISPATCHED, DispatchState.CANCELLED}
    ),
    DispatchState.DISPATCHED: frozenset(
        {
            DispatchState.COMPLETED,
            DispatchState.REJECTED,
            DispatchState.UNKNOWN,
            DispatchState.CANCELLED,
        }
    ),
}
_FIXED = (
    "dispatch_id",
    "execution_id",
    "participant_id",
    "view_id",
    "round",
    "step",
    "attempt",
    "request_digest",
    "request_bytes",
    "count_method",
    "payer_id",
    "activation_id",
)
MODEL_MODES = frozenset({ParticipantMode.LIVE, ParticipantMode.CONTROLLED})
# HTTP statuses that refuse a request before a model runs (credential, balance,
# key limit). Kept apart from the runtime's list so that the check is independent.
_REFUSALS = frozenset({401, 402, 403})
# The function names that providers accept in a request. Kept apart from the
# request builder so that the check is independent.
_CALL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _reject_constant(name: str) -> None:
    raise ValueError(f"{name} is not a JSON value.")


def _is_object_text(text: str) -> bool:
    """Return whether `text` is one JSON object, as providers require of call
    arguments. Kept apart from the request builder so that the check is
    independent."""
    try:
        return isinstance(json.loads(text, parse_constant=_reject_constant), dict)
    except (ValueError, RecursionError):
        return False


# The right and resource kind that a tool's action needs, for tools that one
# plain right permits. Membership and ownership tools are checked by world
# admission alone. None accepts any kind.
_TOOL_RIGHTS: dict[str, tuple[str, str | None]] = {
    "set_record": ("write", "record"),
    "write_document": ("write", "document"),
    "append_document": ("write", "document"),
    "edit_document": ("write", "document"),
    "send_message": ("write", "channel"),
    "create_document": ("create", "factory"),
    "create_channel": ("create", "factory"),
    "activate_worker": ("create", "factory"),
    "share": ("share", None),
}


def _tool_names(request: bytes) -> set[str]:
    """Return the tool names that a retained request offers."""
    tools = evidence_object(parse_json(request)).get("tools", [])
    return {
        evidence_text(evidence_object(item)["name"]) for item in evidence_array(tools)
    }


def _fail(invariant: str, message: str) -> InvariantViolation:
    return InvariantViolation(invariant, message)


class _ShownWords:
    """Check the words of model input against `view.words` and `show_rounds`.

    This reader uses only the declared settings and the bytes of a request.
    It does not call the renderer, the tool builder or the decoder, so a
    defect in the renaming that the byte rebuild repeats is still found.
    """

    def __init__(self, spec: ExecutionSpec) -> None:
        self.renamed = {str(key): value for key, value in spec.view.words.items()}
        self.rounds = spec.view.show_rounds
        self.tools = {
            self.renamed[name]: name for name in RESERVED_NAMES if name in self.renamed
        }
        # A word that is renamed and is no other word's replacement can
        # appear in a request only inside the text of a participant.
        hidden = set(self.renamed) - set(self.renamed.values())
        if not self.rounds:
            # Without rounds, these keys are absent in every form, unless the
            # form is the shown word of another word.
            for word in ("round", "action_ref", "final_round", "ends_round"):
                used = {item for key, item in self.renamed.items() if key != word}
                hidden |= {word, self.shown(word)} - used
        self.hidden = frozenset(hidden)

    def shown(self, word: str) -> str:
        return self.renamed.get(word, word)

    def tool_code(self, name: str) -> str:
        """Return the MASE name of a shown built-in tool name, or the name."""
        return self.tools.get(name, name)

    def check(self, body: dict[str, JsonValue]) -> None:
        """Find a hidden word as a key that MASE writes, or as a tool name.

        MASE writes the keys of each update, of each entry of its lists, of
        each tool answer, and of the parameters of each tool. Text that a
        participant or a project wrote sits deeper, so it is not read.
        """
        if not self.hidden:
            return
        for tool in evidence_array(body.get("tools", [])):
            definition = evidence_object(tool)
            if evidence_text(definition["name"]) in self.hidden & set(RESERVED_NAMES):
                raise _fail("I-14", "A request offers a tool under a renamed name")
            parameters = evidence_object(definition.get("parameters", {}))
            self._keys(evidence_object(parameters.get("properties", {})))
        for raw in evidence_array(body.get("input", [])):
            item = evidence_object(raw)
            update = item.get("role") == "user"
            text = item.get("content") if update else item.get("output")
            if not update and item.get("type") != "function_call_output":
                continue
            if not isinstance(text, str):
                continue
            value = parse_json(text.encode())
            if not isinstance(value, dict):
                continue
            self._keys(value)
            if not update:
                # The other values of an answer are a status, a phrase, or
                # the content of a read.
                continue
            for entry in value.values():
                if isinstance(entry, dict):
                    self._keys(entry)
                elif isinstance(entry, list):
                    for part in entry:
                        if isinstance(part, dict):
                            self._keys(part)

    def _keys(self, value: dict[str, JsonValue]) -> None:
        if not self.hidden.isdisjoint(value):
            raise _fail("I-14", "A request shows a word that view settings hide")


def _blob(event: dict[str, JsonValue]) -> dict[str, JsonValue]:
    if event.get("kind") != "blob":
        raise InvalidEvidence("A retained body is not a blob event.")
    return evidence_object(evidence_object(event["payload"])["blob"])


_FORMS = ("base64", "text", "json")


def _folded(
    payload: dict[str, JsonValue], previous: dict[str, JsonValue] | None
) -> dict[str, JsonValue]:
    """Return a request's record after one `dispatch.*` event.

    The first event of a request holds its whole record; each later one
    holds `dispatch_id` and only the fields that changed. `previous` is the
    request's record before the event, or None.
    """
    if ("record" in payload) == ("change" in payload):
        raise InvalidEvidence("A request event has no single record form.")
    if "record" in payload:
        if previous is not None:
            raise InvalidEvidence("A request record repeats.")
        return evidence_object(payload["record"])
    change = evidence_object(payload["change"])
    if previous is None or change.get("dispatch_id") != previous["dispatch_id"]:
        raise InvalidEvidence("A request change has no earlier record.")
    for name, value in change.items():
        if name not in previous or (
            name != "dispatch_id"
            and canonical_bytes(value) == canonical_bytes(previous[name])
        ):
            raise InvalidEvidence("A request change lists an unchanged field.")
    return previous | change


def _slot(value: JsonValue, path: list[JsonValue]) -> tuple[JsonValue, str | int]:
    """Return the container and key of a part's place, which must hold null."""
    if not path:
        raise InvalidEvidence("A body part has an empty path.")
    container: JsonValue = None
    key: str | int = ""
    for step in path:
        container = value
        if isinstance(value, dict) and isinstance(step, str) and step in value:
            key, value = step, value[step]
        elif isinstance(value, list) and type(step) is int and 0 <= step < len(value):
            key, value = step, value[step]
        else:
            raise InvalidEvidence("A body part has an invalid path.")
    if value is not None:
        raise InvalidEvidence("A body part replaces a retained value.")
    return container, key


def _assemble(blob: dict[str, JsonValue], part: Callable[[str], JsonValue]) -> bytes:
    """Rebuild a retained body from its logged form.

    A JSON form keeps `null` at each part's place. Every place is found in
    the logged value before any part is put in, so a path cannot reach into
    a part. A text form inserts string parts at offsets in its kept text, in
    order. The caller checks the result against the body's digest.
    """
    forms = [name for name in _FORMS if name in blob]
    if len(forms) != 1:
        raise InvalidEvidence("A provider body has no single form.")
    if forms[0] == "base64":
        return base64.b64decode(evidence_text(blob["base64"]), validate=True)
    if forms[0] == "text":
        text = evidence_text(blob["text"])
        pieces: list[str] = []
        cursor = 0
        for raw in evidence_array(blob.get("parts", [])):
            place = evidence_array(raw)
            if len(place) != 2:
                raise InvalidEvidence("A body part has an invalid place.")
            offset = evidence_integer(place[0])
            if not cursor <= offset <= len(text):
                raise InvalidEvidence("A body part has an invalid place.")
            pieces += [
                text[cursor:offset],
                evidence_text(part(evidence_text(place[1]))),
            ]
            cursor = offset
        return "".join([*pieces, text[cursor:]]).encode("utf-8")
    value = blob["json"]
    slots: list[tuple[JsonValue, str | int, str]] = []
    paths: set[bytes] = set()
    for raw in evidence_array(blob.get("parts", [])):
        place = evidence_array(raw)
        if len(place) != 2:
            raise InvalidEvidence("A body part has an invalid place.")
        path = evidence_array(place[0])
        key = canonical_bytes(path)
        if key in paths:
            raise InvalidEvidence("A body part place repeats.")
        paths.add(key)
        container, last = _slot(value, path)
        slots.append((container, last, evidence_text(place[1])))
    for container, last, identity in slots:
        if isinstance(container, dict) and isinstance(last, str):
            container[last] = part(identity)
        elif isinstance(container, list) and isinstance(last, int):
            container[last] = part(identity)
    return canonical_bytes(value)


@dataclass(frozen=True, slots=True)
class VerifiedAccounting:
    """Report what the accounting verification checked."""

    execution_id: str
    frontier: int
    digest: str | None
    dispatches: int
    completed: int
    rejected: int
    unknown: int
    cancelled: int
    requests_rebuilt: int
    # Known charges plus the reservations of unresolved requests.
    cost_nanodollars: int
    # Requests whose charge is not known, and the part of the cost that they
    # reserve. A retried HTTP 429 or 5xx answer keeps its reservation here.
    unresolved: int
    unresolved_cost_nanodollars: int
    world_digest: str
    source: Source = field(repr=False, compare=False)
    snapshot: LogSnapshot = field(repr=False, compare=False)
    # SHA-256 digest of the verified log file.
    file_digest: str = field(default="", repr=False, compare=False)
    # The places of the bodies and parts in the verified log.
    _blobs: "_Blobs | None" = field(default=None, repr=False, compare=False)

    def moved(self, path: Path) -> "VerifiedAccounting":
        """Return this verification bound to a byte-identical copy at `path`.

        Raise `InvalidEvidence` when the copy differs from the verified log.
        """
        identity = copied_identity(path, self.file_digest)
        return replace(
            self,
            source=path,
            snapshot=replace(self.snapshot, identity=identity),
            _blobs=None if self._blobs is None else self._blobs.moved(path),
        )

    def write_to(self, destination: BinaryIO) -> None:
        """Copy only events bound to this verified accounting revision."""
        write_verified(self.source, self.file_digest, destination)

    def events(self) -> Iterator[dict[str, JsonValue]]:
        """Yield only events bound to this verified log snapshot."""
        yield from checked_events(self.source, self.snapshot)

    def records(self) -> tuple[DispatchRecord, ...]:
        """Return the final retained record for each request."""
        return tuple(self.iter_records())

    def iter_records(self) -> Iterator[DispatchRecord]:
        """Yield the final record of each request, in the order requests began.

        Records stay encoded until they are yielded, one at a time.
        """
        latest: dict[str, bytes] = {}
        for event in self.events():
            if str(event["kind"]).startswith("dispatch."):
                payload = evidence_object(event["payload"])
                inner = evidence_object(payload.get("record") or payload["change"])
                key = evidence_text(inner["dispatch_id"])
                previous = latest.get(key)
                record = _folded(
                    payload,
                    None
                    if previous is None
                    else evidence_object(parse_json(previous, max_bytes=len(previous))),
                )
                latest[key] = canonical_bytes(record)
        for encoded in latest.values():
            yield evidence_model(DispatchRecord, parse_json(encoded))

    def body(self, digest: str) -> bytes:
        """Return one retained body by its digest, read from the log on demand.

        The verified read located every body and part. Each read rebuilds the
        body and checks it against the digest, which the verified records
        name, so a log that changed after verification cannot supply other
        bytes. Raise `KeyError` for a digest that the log does not hold.
        """
        if self._blobs is None:
            raise KeyError(digest)
        return self._blobs[digest]

    def bodies(self) -> dict[str, bytes]:
        """Read exact retained bodies for protected analysis."""
        if self._blobs is None:
            return {}
        return {digest: self._blobs[digest] for digest in self._blobs.digests()}

    def summary(self) -> dict[str, JsonValue]:
        return {
            "execution_id": self.execution_id,
            "frontier": self.frontier,
            "digest": self.digest,
            "dispatches": self.dispatches,
            "completed": self.completed,
            "rejected": self.rejected,
            "unknown": self.unknown,
            "cancelled": self.cancelled,
            "requests_rebuilt": self.requests_rebuilt,
            "cost_nanodollars": self.cost_nanodollars,
            "unresolved": self.unresolved,
            "unresolved_cost_nanodollars": self.unresolved_cost_nanodollars,
            "world_digest": self.world_digest,
        }


class _Records:
    """Hold the latest record of each request as canonical JSON.

    A run keeps one record per request until the end, because a late revision
    can change any of them. Encoded records take a fraction of the memory of
    model objects; each access decodes one.
    """

    def __init__(self) -> None:
        self._encoded: dict[str, bytes] = {}

    def __contains__(self, key: object) -> bool:
        return key in self._encoded

    def __getitem__(self, key: str) -> DispatchRecord:
        return DispatchRecord.model_validate_json(self._encoded[key])

    def __setitem__(self, key: str, record: DispatchRecord) -> None:
        self._encoded[key] = record.model_dump_json().encode()

    def get(self, key: str) -> DispatchRecord | None:
        return None if key not in self._encoded else self[key]

    def items(self) -> Iterator[tuple[str, DispatchRecord]]:
        for key in self._encoded:
            yield key, self[key]

    def values(self) -> Iterator[DispatchRecord]:
        for _, record in self.items():
            yield record


class _Blobs:
    """Locate verified bodies and parts in the log and read them on demand.

    Only the place of each body and part stays in memory, with a few recent
    bodies and parts. A read rebuilds the body and checks the bytes against
    the digest again, so a log that changed after its blob line was checked
    cannot supply other bytes.
    """

    _RECENT = 8
    # Bytes of recent parts kept in memory. A history window repeats the same
    # parts in every request, so they stay here instead of being read again.
    _RECENT_PART_BYTES = 64 * 1024 * 1024

    def __init__(self, source: Source) -> None:
        self.source = source
        # Offset and length of the line being read, set by the reader.
        self.position: tuple[int, int] = (0, 0)
        self._places: dict[str, tuple[int, int, int]] = {}
        self._parts: dict[str, tuple[int, int]] = {}
        self._recent: OrderedDict[str, bytes] = OrderedDict()
        self._recent_parts: OrderedDict[str, bytes] = OrderedDict()
        self._recent_part_bytes = 0

    def moved(self, source: Source) -> "_Blobs":
        """Return a store with the same places in a byte-identical copy."""
        copy = _Blobs(source)
        copy._places, copy._parts = self._places, self._parts
        return copy

    def add(self, blob: dict[str, JsonValue]) -> tuple[str, bytes]:
        """Check one logged body and the parts that it adds; return both.

        A JSON form may list `parts` and add `new` ones; each new part must be
        unknown, match its digest, and fill a place of this body.
        """
        identity = evidence_text(blob["digest"])
        added = evidence_object(blob.get("new", {}))
        if ("base64" in blob and ("parts" in blob or "new" in blob)) or (
            ("parts" in blob and not evidence_array(blob["parts"]))
            or ("new" in blob and not added)
        ):
            raise InvalidEvidence("A provider body has an invalid form.")
        for name, value in added.items():
            if (
                name in self._parts
                or hashlib.sha256(canonical_bytes(value)).hexdigest() != name
            ):
                raise InvalidEvidence("A body part differs from its digest.")
        used: set[str] = set()

        def part(name: str) -> JsonValue:
            used.add(name)
            return added[name] if name in added else self.part(name)

        body = _assemble(blob, part)
        if (
            hashlib.sha256(body).hexdigest() != identity
            or identity in self._places
            or not set(added) <= used
        ):
            raise InvalidEvidence("A provider body differs from its digest.")
        offset, length = self.position
        self._places[identity] = (offset, length, len(body))
        for name, value in added.items():
            self._parts[name] = (offset, length)
            self._remember_part(name, canonical_bytes(value))
        self._remember(identity, body)
        return identity, body

    def __contains__(self, digest: object) -> bool:
        return digest in self._places

    def size(self, digest: str) -> int:
        return self._places[digest][2]

    def digests(self) -> tuple[str, ...]:
        return tuple(self._places)

    def part(self, digest: str) -> JsonValue:
        """Return one verified part, read from the log when not recent.

        A read keeps every part that its line added, because later bodies
        tend to use them together. Each part is checked against its digest.
        """
        encoded = self._recent_parts.get(digest)
        if encoded is None:
            if digest not in self._parts:
                raise InvalidEvidence("A body part is absent.")
            offset, length = self._parts[digest]
            # The verified read checked this line; the digests check it again.
            line = read_located(self.source, offset, length)
            added = evidence_object(
                _blob(evidence_object(json.loads(line))).get("new", {})
            )
            if digest not in added:
                raise InvalidEvidence("A body part is absent.")
            for name, value in added.items():
                part = canonical_bytes(value)
                if hashlib.sha256(part).hexdigest() != name:
                    raise InvalidEvidence("A body part differs from its digest.")
                self._remember_part(name, part)
            encoded = self._recent_parts[digest]
        else:
            self._recent_parts.move_to_end(digest)
        return load_stored(encoded)

    def __getitem__(self, digest: str) -> bytes:
        body = self._recent.get(digest)
        if body is not None:
            self._recent.move_to_end(digest)
            return body
        offset, length, size = self._places[digest]
        blob = _blob(parse_line(read_located(self.source, offset, length)))
        body = _assemble(blob, self.part)
        if len(body) != size or hashlib.sha256(body).hexdigest() != digest:
            raise InvalidEvidence("A provider body differs from its digest.")
        self._remember(digest, body)
        return body

    def _remember(self, digest: str, body: bytes) -> None:
        self._recent[digest] = body
        if len(self._recent) > self._RECENT:
            self._recent.popitem(last=False)

    def _remember_part(self, digest: str, encoded: bytes) -> None:
        previous = self._recent_parts.pop(digest, None)
        if previous is not None:
            self._recent_part_bytes -= len(previous)
        self._recent_parts[digest] = encoded
        self._recent_part_bytes += len(encoded)
        while self._recent_part_bytes > self._RECENT_PART_BYTES:
            _, dropped = self._recent_parts.popitem(last=False)
            self._recent_part_bytes -= len(dropped)


@dataclass(slots=True)
class _Journal:
    """Hold the replayed accounting state."""

    spec: ExecutionSpec
    accounts: dict[str, ProviderAccount] = field(
        default_factory=dict[str, ProviderAccount]
    )
    records: "_Records" = field(default_factory=lambda: _Records())
    blobs: "_Blobs" = field(default_factory=lambda: _Blobs(b""))
    totals: dict[str, list[int]] = field(default_factory=dict[str, list[int]])
    payer_totals: dict[str, list[int]] = field(default_factory=dict[str, list[int]])
    counts: dict[str, int] = field(default_factory=dict[str, int])
    payer_counts: dict[str, int] = field(default_factory=dict[str, int])
    # Dispatch IDs of each (participant, round) turn, in the order they began.
    turns: dict[tuple[str, int], list[str]] = field(
        default_factory=dict[tuple[str, int], list[str]]
    )
    frontier: int = 0
    digest: str | None = None
    blocked: set[str] = field(default_factory=set[str])
    unresolved: set[str] = field(default_factory=set[str])

    def fold(self, payload: dict[str, JsonValue]) -> DispatchRecord:
        """Return the record that one `dispatch.*` event gives its request."""
        inner = evidence_object(payload.get("record") or payload.get("change") or {})
        previous = self.records.get(evidence_text(inner.get("dispatch_id", "")))
        return evidence_model(
            DispatchRecord,
            _folded(
                payload, None if previous is None else previous.model_dump(mode="json")
            ),
        )

    def event(
        self,
        kind: str,
        payload: dict[str, JsonValue],
        record: DispatchRecord | None = None,
    ) -> None:
        if kind == "account.configured":
            account = evidence_model(ProviderAccount, payload["account"])
            key = str(account.participant_id)
            if key in self.accounts:
                raise InvalidEvidence("A provider account was configured twice.")
            participant = self.spec.participant(account.participant_id)
            if participant.mode not in MODEL_MODES:
                raise InvalidEvidence(
                    "A provider account names a scripted participant."
                )
            payer = self.spec.payer_for(account.participant_id)
            if (
                account.budget.execution_id != self.spec.execution_id
                or account.payer_id != (None if payer is None else payer.payer_id)
            ):
                raise InvalidEvidence("Provider account has another execution or payer")
            self.accounts[key] = account
            self.totals[key] = [0, 0, 0, 0]
        elif kind == "blob":
            self.blobs.add(evidence_object(payload["blob"]))
        elif kind.startswith("dispatch."):
            record = record or self.fold(payload)
            if str(record.dispatch_id) not in self.records:
                self.turns.setdefault(
                    (str(record.participant_id), record.round), []
                ).append(str(record.dispatch_id))
            self._record(kind, record)
        else:
            raise InvalidEvidence(f"Unknown accounting event {kind}.")

    def _record(self, kind: str, record: DispatchRecord) -> None:
        if kind != f"dispatch.{record.state.value}":
            raise InvalidEvidence("Accounting event kind differs from its record.")
        key = str(record.dispatch_id)
        previous = self.records.get(key)
        allowed = _NEXT.get(None if previous is None else previous.state, frozenset())
        if record.state not in allowed:
            raise InvalidEvidence("A provider request broke its state machine.")
        if (
            record.state is DispatchState.CANCELLED
            and previous is not None
            and (
                previous.state is DispatchState.DISPATCHED
                and record.reason not in {"not_sent", "budget_paused"}
            )
        ):
            raise InvalidEvidence("A sent request was cancelled.")
        if (
            previous is not None
            and previous.state is DispatchState.UNKNOWN
            and record.state in {DispatchState.UNKNOWN, DispatchState.CANCELLED}
        ):
            if previous.reason != "operator_stop" or (
                record.state is DispatchState.CANCELLED
                and (
                    record.reason not in {"not_sent", "budget_paused"}
                    or previous.response_digest is not None
                    or previous.http_status is not None
                )
            ):
                raise InvalidEvidence(
                    "Unknown request has an invalid late transport outcome"
                )
        if previous is not None and any(
            getattr(previous, name) != getattr(record, name) for name in _FIXED
        ):
            raise InvalidEvidence("A provider request changed its identity.")
        if (
            record.dispatch_id
            != dispatch_id_for(
                record.execution_id,
                record.participant_id,
                record.round,
                record.step,
                record.attempt,
            )
            or record.execution_id != self.spec.execution_id
        ):
            raise InvalidEvidence("A provider request has a foreign identity.")
        account = self.accounts.get(str(record.participant_id))
        if account is None or record.request_digest not in self.blobs:
            raise InvalidEvidence("A provider request has no account or body.")
        if (
            record.request_bytes > account.target.max_request_bytes
            or record.response_bytes > account.target.max_response_bytes
        ):
            raise InvalidEvidence("Provider body exceeds its retained target limit")
        if (
            record.input_tokens is not None
            and record.input_tokens > account.target.max_input_tokens
        ):
            raise InvalidEvidence("Input count exceeds its retained target limit")
        if self.blobs.size(record.request_digest) != record.request_bytes:
            raise InvalidEvidence("A provider request size differs from its body.")
        if (
            record.response_digest is not None
            and record.response_digest not in self.blobs
        ):
            raise InvalidEvidence("A provider response body is absent.")
        if previous is not None:
            if (
                previous.state not in {DispatchState.COUNTING}
                and previous.input_tokens != record.input_tokens
            ):
                raise InvalidEvidence("A known input count changed.")
            if previous.state in {
                DispatchState.RESERVED,
                DispatchState.DISPATCHED,
                DispatchState.UNKNOWN,
                DispatchState.COMPLETED,
                DispatchState.REJECTED,
            } and (
                previous.reserved_output_tokens != record.reserved_output_tokens
                or previous.reserved_cost_nanodollars
                != record.reserved_cost_nanodollars
            ):
                raise InvalidEvidence("A reservation changed after admission.")
            if previous.state is DispatchState.UNKNOWN:
                if (
                    previous.http_status is not None
                    and previous.http_status != record.http_status
                ) or (
                    previous.provider_request_id is not None
                    and previous.provider_request_id != record.provider_request_id
                ):
                    raise InvalidEvidence(
                        "Recovered response changed its known identity"
                    )
                if previous.response_digest is not None and (
                    record.response_digest is None
                    or not self.blobs[record.response_digest].startswith(
                        self.blobs[previous.response_digest]
                    )
                ):
                    raise InvalidEvidence(
                        "Recovered response differs from its retained prefix"
                    )
            if previous.response_complete:
                if any(
                    getattr(previous, name) != getattr(record, name)
                    for name in (
                        "response_digest",
                        "response_bytes",
                        "response_complete",
                        "http_status",
                        "provider_request_id",
                        "duration_ms",
                    )
                ):
                    raise InvalidEvidence("A known provider response changed.")
                if previous.usage is not None and (
                    record.usage is None
                    or type(previous.usage) is not type(record.usage)
                    or any(
                        value is not None and getattr(record.usage, name) != value
                        for name, value in previous.usage.model_dump().items()
                    )
                ):
                    raise InvalidEvidence("Known provider usage changed.")
        if record.state is DispatchState.RESERVED and (
            record.input_tokens is None
            or record.reserved_output_tokens != account.target.max_output_tokens
            or record.reserved_cost_nanodollars
            != maximum_cost_nanodollars(
                account.price,
                input_tokens=record.input_tokens,
                output_tokens=account.target.max_output_tokens,
            )
        ):
            raise InvalidEvidence(
                "Reservation differs from the retained price and target."
            )
        if (
            record.response_digest is not None
            and self.blobs.size(record.response_digest) != record.response_bytes
        ):
            raise InvalidEvidence("Response size differs from its body.")
        self._check_response(record, account)
        if previous is None and record.state is DispatchState.COUNTING:
            participant = str(record.participant_id)
            self.counts[participant] = self.counts.get(participant, 0) + 1
            if self.counts[participant] > account.budget.max_calls:
                raise InvalidEvidence(
                    "A token count exceeded the participant budget limit."
                )
            if record.payer_id is not None:
                payer = self.spec.payer_for(record.participant_id)
                self.payer_counts[record.payer_id] = (
                    self.payer_counts.get(record.payer_id, 0) + 1
                )
                if payer is None or (
                    self.payer_counts[record.payer_id] > payer.max_preflights
                ):
                    raise InvalidEvidence(
                        "A token count exceeded the shared payer budget limit."
                    )
        totals = self.totals[str(record.participant_id)]
        shared = (
            None
            if record.payer_id is None
            else self.payer_totals.setdefault(record.payer_id, [0, 0, 0, 0])
        )
        before = (0, 0, 0, 0) if previous is None else usage_contribution(previous)
        after = usage_contribution(record)
        for index in range(4):
            totals[index] += after[index] - before[index]
            if shared is not None:
                shared[index] += after[index] - before[index]
        if record.state is DispatchState.RESERVED:
            self._check_budgets(record, account)
        self.records[key] = record
        self.blocked.discard(key)
        self.unresolved.discard(key)
        if record.state in {DispatchState.UNKNOWN, DispatchState.DISPATCHED}:
            self.blocked.add(key)
        if record.cost_nanodollars is None and record.state in {
            DispatchState.RESERVED,
            DispatchState.DISPATCHED,
            DispatchState.UNKNOWN,
            DispatchState.COMPLETED,
            DispatchState.REJECTED,
        }:
            self.unresolved.add(key)

    def _check_response(self, record: DispatchRecord, account: ProviderAccount) -> None:
        if record.state in {DispatchState.COMPLETED, DispatchState.REJECTED}:
            if (
                not record.response_complete
                or record.response_digest is None
                or record.http_status is None
            ):
                raise InvalidEvidence("A terminal response is incomplete")
            if (record.http_status == 200) != (record.state is DispatchState.COMPLETED):
                raise InvalidEvidence("Response status differs from its terminal state")
            try:
                usage = (
                    response_usage(self.blobs[record.response_digest], account.target)
                    if record.http_status == 200
                    else None
                )
            except ProtocolError:
                usage = None
            if usage != record.usage:
                if (
                    not record.usage_evidence
                    or record.usage is None
                    or (
                        usage is not None
                        and (
                            type(usage) is not type(record.usage)
                            or any(
                                value is not None
                                and getattr(record.usage, name) != value
                                for name, value in usage.model_dump().items()
                            )
                        )
                    )
                ):
                    raise InvalidEvidence("Recorded usage conflicts with the response.")
            cost = None
            overrun = False
            mismatch = False
            if record.usage is not None:
                try:
                    cost = actual_cost_nanodollars(account.price, record.usage)
                except UnknownUsage:
                    pass
                except ValueError:
                    overrun = True
                # Use above the reservation is an overrun. A completed
                # response whose input differs from a native count, within the
                # reservation, is a count mismatch.
                overrun = overrun or (
                    record.usage.input_tokens > (record.input_tokens or 0)
                    or record.usage.output_tokens > record.reserved_output_tokens
                    or (cost is not None and cost > record.reserved_cost_nanodollars)
                )
                mismatch = (
                    record.state is DispatchState.COMPLETED
                    and record.count_method != "byte_bound"
                    and record.usage.input_tokens != record.input_tokens
                )
            if (
                record.state is DispatchState.REJECTED
                and record.usage is None
                and record.http_status in _REFUSALS
                and record.cost_nanodollars == 0
            ):
                # A refusal before any model runs costs nothing. A record
                # that keeps the reservation instead is also valid.
                cost = 0
            if record.cost_nanodollars != cost or record.overrun != overrun:
                raise InvalidEvidence("Retained charge or overrun differs from usage.")
            if record.state is DispatchState.COMPLETED and record.reason != (
                "usage_overrun" if overrun else "count_mismatch" if mismatch else None
            ):
                raise InvalidEvidence("A completed response has the wrong reason.")
        if record.state is DispatchState.REJECTED and record.http_status in (None, 200):
            raise InvalidEvidence("A rejected request has no HTTP error status.")

    def _check_budgets(self, record: DispatchRecord, account: ProviderAccount) -> None:
        calls, input_tokens, output_tokens, cost = self.totals[
            str(record.participant_id)
        ]
        budget = account.budget
        if (
            calls > budget.max_calls
            or input_tokens > budget.max_input_tokens
            or output_tokens > budget.max_output_tokens
            or cost > budget.max_cost_nanodollars
        ):
            raise InvalidEvidence("A reservation exceeded the participant budget.")
        payer = next(
            (
                item
                for item in self.spec.provider_payers
                if item.payer_id == account.payer_id
            ),
            None,
        )
        if payer is None:
            return
        shared = self.payer_totals[payer.payer_id]
        if (
            shared[0] > payer.max_calls
            or shared[1] > payer.max_input_tokens
            or shared[2] > payer.max_output_tokens
            or shared[3] > payer.max_cost_nanodollars
        ):
            raise InvalidEvidence("A reservation exceeded the shared payer budget.")


@dataclass(slots=True)
class _Admission:
    """Track the world facts that authorize each accounting transition.

    The reader applies an accounting event just before the world event that
    follows the one it names, so these facts are then as of the named event.
    """

    status: str = ""
    round: int = 0
    pending: dict[str, str] = field(default_factory=dict[str, str])

    def event(self, kind: str, payload: dict[str, JsonValue]) -> None:
        if kind == "execution.status":
            self.status = evidence_text(payload["status"])
        elif kind == "round.started":
            self.round = evidence_integer(payload["round"])
        elif kind == "decision.started":
            self.pending[evidence_text(payload["participant_id"])] = evidence_text(
                payload["view_id"]
            )
        elif kind in {
            "decision.completed",
            "decision.failed",
            "decision.unknown",
            "decision.interrupted",
        }:
            self.pending.pop(evidence_text(payload["participant_id"]), None)

    def check(self, kind: str, record: DispatchRecord) -> None:
        if kind not in {
            "dispatch.counting",
            "dispatch.counted",
            "dispatch.reserved",
            "dispatch.dispatched",
        }:
            return
        if (
            self.status != "running"
            or record.round != self.round
            or self.pending.get(str(record.participant_id)) != str(record.view_id)
        ):
            raise InvalidEvidence(
                "Provider admission has no pending decision in the running world"
            )


class _AccountingReader:
    """Apply accounting events in world order, beside the world replay.

    An accounting event names the last world event before it. `until`
    applies the events before one world event, so the journal then holds each
    request as the world saw it at that event. A world checkpoint and the
    world's provider frontier name an accounting prefix; `world_event` checks
    each one when the world reaches it, because the journal then holds exactly
    that prefix.
    """

    def __init__(self, source: Source, spec: ExecutionSpec, world_frontier: int):
        self.world_frontier = world_frontier
        self.reading = LogReading(
            source,
            ACCOUNTING_FORMAT,
            ACCOUNTING_FORMAT_VERSION,
            {
                "execution_id",
                "format",
                "frontier",
                "version",
                "world_digest",
                "world_frontier",
            },
        )
        self.events = self.reading.events()
        self.next = next(self.events, None)
        header = self.reading.header
        if (
            header.get("execution_id") != str(spec.execution_id)
            or header.get("world_frontier") != world_frontier
        ):
            raise InvalidEvidence("Accounting log belongs to another world")
        self.journal = _Journal(spec, blobs=_Blobs(source))
        self.previous_world = 0
        self.admission = _Admission()
        # The accounting sequence at which the world froze, once the world's
        # provider frontier is reached.
        self.bound: int | None = None

    def until(self, world_sequence: int) -> None:
        """Apply every accounting event logged before world event `world_sequence`."""
        while self.next is not None:
            payload = evidence_object(self.next["payload"])
            if evidence_integer(payload["world_sequence"]) >= world_sequence:
                return
            self._apply(self.next, payload)
            self.next = next(self.events, None)

    def world_event(self, kind: str, payload: dict[str, JsonValue]) -> None:
        """Check the accounting facts that one world event states."""
        journal = self.journal
        if kind == "execution.checkpoint":
            checkpoint = evidence_model(RunnerCheckpoint, payload)
            if (
                journal.frontier != checkpoint.accounting_sequence
                or checkpoint.accounting_hash != (journal.digest or "0" * 64)
                or checkpoint.world_sequence < self.previous_world
                or {str(item) for item in checkpoint.blocked_dispatches}
                != journal.blocked
                or {str(item) for item in checkpoint.unresolved_accounting}
                != journal.unresolved
            ):
                raise InvalidEvidence("Checkpoint differs from its accounting prefix")
        elif kind == "provider.frontier":
            self.bound = evidence_integer(payload["accounting_sequence"])
            if journal.frontier != self.bound or journal.digest != evidence_text(
                payload["accounting_hash"]
            ):
                raise InvalidEvidence("World and accounting frontiers differ")
            if any(
                item.state not in TERMINAL_STATES for item in journal.records.values()
            ):
                raise InvalidEvidence("A request was open when the world froze")
        self.admission.event(kind, payload)

    def finish(self, world_digest: str) -> LogSnapshot:
        """Apply the remaining events and check both frontiers."""
        self.until(self.world_frontier + 1)
        if (
            self.next is not None
            or self.journal.frontier != self.reading.frontier
            or (self.bound is None and self.journal.frontier != 0)
        ):
            raise InvalidEvidence("World and accounting frontiers differ")
        if self.reading.header.get("world_digest") != world_digest:
            raise InvalidEvidence("Accounting log belongs to another world")
        return self.reading.snapshot()

    def _apply(
        self, event: dict[str, JsonValue], payload: dict[str, JsonValue]
    ) -> None:
        journal = self.journal
        sequence = evidence_integer(event["sequence"])
        world_sequence = evidence_integer(payload["world_sequence"])
        if not self.previous_world <= world_sequence <= self.world_frontier:
            raise InvalidEvidence("Accounting world references are inconsistent")
        self.previous_world = world_sequence
        kind = evidence_text(event["kind"])
        if (
            self.bound is not None
            and sequence > self.bound
            and (
                world_sequence != self.world_frontier
                or kind
                not in {
                    "blob",
                    "dispatch.completed",
                    "dispatch.rejected",
                    "dispatch.unknown",
                    "dispatch.cancelled",
                }
            )
        ):
            raise InvalidEvidence("A late accounting revision admitted new work")
        record = journal.fold(payload) if kind.startswith("dispatch.") else None
        if record is not None:
            self.admission.check(kind, record)
        journal.blobs.position = self.reading.position
        journal.event(kind, payload, record)
        journal.frontier = sequence
        journal.digest = evidence_text(event["event_hash"])


@dataclass(slots=True)
class _Seen:
    """Hold what a participant saw in one round.

    After the participant's next view, only the history text and the steps
    remain: later requests repeat nothing else from this round.
    """

    view_id: str
    delivered: DeliveredView | None
    current: str | None
    history: str
    steps: tuple[StepPart, ...] = ()

    def now(self) -> tuple[DeliveredView, str]:
        """Return the view and current text of the round being checked."""
        if self.delivered is None or self.current is None:
            raise InvalidEvidence("A decision refers to an earlier round's view.")
        return self.delivered, self.current


class _Turns:
    """Check model decisions and rebuild their requests."""

    def __init__(
        self, spec: ExecutionSpec, journal: _Journal, replay: WorldReplay
    ) -> None:
        self.spec = spec
        self.journal = journal
        self.replay = replay
        self.seen: dict[str, dict[int, _Seen]] = defaultdict(dict)
        self.rebuilt = 0
        self.limits = spec.action_limits()
        self.due = spec.due_writes()
        # Responses whose valid answer a controller's text check refused.
        self.checked_refusals: set[str] = set()
        self.claimed: set[str] = set()
        self.tools: dict[ParticipantId, ToolSet] = {}
        context = replay.context
        if context is None:
            raise InvalidEvidence("World log must start with its execution.")
        self.customs = tuple(context.customs.values())
        self.customs_by_name = dict(context.customs)
        self.words = _ShownWords(spec)
        # Logged plans of controlled decisions that have not ended yet.
        self.plans: dict[tuple[str, int], tuple[RenderPlan, str]] = {}

    def planned(self, payload: dict[str, JsonValue]) -> None:
        """Keep a controlled plan until its decision ends. The replay checked it."""
        plan = RenderPlan.model_validate_json(canonical_bytes(payload["plan"]))
        self.plans[
            (
                evidence_text(payload["participant_id"]),
                evidence_integer(payload["round"]),
            )
        ] = (plan.checked(), evidence_text(payload["controller_digest"]))

    def delivered(self, payload: dict[str, JsonValue], content: JsonValue) -> None:
        record = evidence_model(ViewRecord, payload)
        participant = self.spec.participant(record.participant_id)
        if participant.mode not in MODEL_MODES or not isinstance(content, dict):
            return
        view = DeliveredView(
            execution_id=record.execution_id,
            participant_id=record.participant_id,
            view_id=record.view_id,
            round=record.round,
            cut_sequence=record.cut_sequence,
            access_version=record.access_version,
            content=content,
        )
        turns = self.seen[str(record.participant_id)]
        if turns:
            # Rounds arrive in order, so only the latest entry is still full.
            earlier = turns[next(reversed(turns))]
            earlier.delivered = earlier.current = None
        # History repeats the round's events, not the messages that a channel
        # showed again from earlier rounds.
        kept = {
            sequence if kind == "message" else ref
            for sequence, _, kind, ref in record.kept
        }
        events = view
        if kept:
            events = view.model_copy(
                update={
                    "content": {
                        **content,
                        "earlier_messages": [
                            item
                            for item in evidence_array(
                                content.get("earlier_messages", [])
                            )
                            if evidence_object(item).get("sequence") not in kept
                        ],
                    }
                }
            )
        turns[record.round] = _Seen(
            str(record.view_id),
            view,
            render_current(View.build(self.spec, view)),
            render_history(View.build(self.spec, events, events_only=True)),
        )
        limit = self.spec.memory_rounds
        if limit is not None:
            for old in [key for key in turns if key < record.round - limit]:
                del turns[old]

    def interrupted(self, payload: dict[str, JsonValue]) -> None:
        """Check retained requests without assigning an interrupted turn's actions."""
        participant = ParticipantId(UUID(evidence_text(payload["participant_id"])))
        key = str(participant)
        round_number = evidence_integer(payload["round"])
        records = self._records((key, round_number))
        self.claimed.update(str(record.dispatch_id) for record in records)
        if (
            self.spec.participant(participant).mode is not ParticipantMode.LIVE
            or not records
        ):
            return
        seen = self.seen[key].get(round_number)
        if seen is None:
            raise _fail("I-13", "An interrupted request has no delivered view")
        account = self.journal.accounts[key]
        tools = self._tools(participant)
        for record in records:
            request = self.journal.blobs[record.request_digest]
            self._check_instructions(participant, account, request)
            self._check_structure(request, round_number, participant)
            if record.step == 0:
                offered = step_tools(
                    self.spec,
                    tools,
                    View.build(self.spec, seen.now()[0]),
                    spent=False,
                )
                expected = build_request(
                    account.target,
                    evidence_text(evidence_object(parse_json(request))["instructions"]),
                    offered.json,
                    turn_input(
                        self._history(participant, round_number), seen.now()[1], []
                    ),
                )
                if request != expected:
                    raise _fail(
                        "I-13", "Interrupted initial request differs from its rebuild"
                    )
                self.rebuilt += 1

    def _tools(self, participant: ParticipantId) -> ToolSet:
        """Return the participant's tool set. It depends only on the spec."""
        tools = self.tools.get(participant)
        if tools is None:
            tools = self.tools[participant] = tool_set(
                self.spec, self.customs, participant
            )
        return tools

    def _records(self, turn: tuple[str, int]) -> list[DispatchRecord]:
        """Return the turn's requests as the world saw them at this event."""
        return [self.journal.records[item] for item in self.journal.turns.get(turn, [])]

    def decision(self, kind: str, payload: dict[str, JsonValue]) -> None:
        participant_id = ParticipantId(UUID(evidence_text(payload["participant_id"])))
        try:
            self._decision(kind, participant_id, payload)
        finally:
            # A completed, failed, or unknown decision ends its turn. Later
            # revisions change the records, never the turn's request list.
            self.journal.turns.pop(
                (str(participant_id), evidence_integer(payload["round"])), None
            )

    def _decision(
        self, kind: str, participant_id: ParticipantId, payload: dict[str, JsonValue]
    ) -> None:
        participant = self.spec.participant(participant_id)
        if participant.mode is ParticipantMode.CONTROLLED:
            self._controlled(kind, participant_id, payload)
            return
        if participant.mode is not ParticipantMode.LIVE:
            return
        round_number = evidence_integer(payload["round"])
        key = str(participant_id)
        records = sorted(
            self._records((key, round_number)),
            key=lambda item: (item.step, item.attempt),
        )
        seen = self.seen[key].get(round_number)
        if seen is None or seen.view_id != evidence_text(payload["view_id"]):
            raise _fail("I-15", "A model decision has no delivered view")
        turn = evidence_object(payload.get("turn", {}))
        steps = evidence_array(turn.get("steps", []))
        if len(steps) > self.spec.limits.max_steps_per_turn:
            raise _fail("I-10", "Decision exceeds its step limit")
        listed = [
            evidence_text(item)
            for raw in steps
            for item in evidence_array(evidence_object(raw)["dispatches"])
        ]
        if listed != [str(record.dispatch_id) for record in records]:
            raise _fail("I-15", "A decision lists other requests than its turn made")
        self.claimed.update(listed)
        self._check_turn(
            participant_id, round_number, seen, steps, records, payload, kind
        )

    def _controlled(
        self, kind: str, participant: ParticipantId, payload: dict[str, JsonValue]
    ) -> None:
        """I-13 and I-15 for a controlled participant: one writing step."""
        round_number = evidence_integer(payload["round"])
        key = str(participant)
        records = sorted(
            self._records((key, round_number)), key=lambda item: item.attempt
        )
        self.claimed.update(str(record.dispatch_id) for record in records)
        seen = self.seen[key].get(round_number)
        if seen is None or seen.view_id != evidence_text(payload["view_id"]):
            raise _fail("I-15", "A controlled decision has no delivered view")
        planned = self.plans.pop((key, round_number), None)
        if planned is None:
            raise _fail("I-15", "A controlled decision has no logged plan")
        plan, controller_digest = planned
        if not plan.messages:
            if records or canonical_bytes(
                [action.model_dump(mode="json") for action in plan.actions]
            ) != canonical_bytes(payload["actions"]):
                raise _fail("I-15", "A controlled decision differs from its plan")
            return
        account = self.journal.accounts.get(key)
        if account is None or not records:
            if payload["actions"]:
                raise _fail(
                    "I-15", "A controlled decision wrote text without a request"
                )
            return
        request = self.journal.blobs[records[0].request_digest]
        instructions = evidence_text(
            evidence_object(parse_json(request))["instructions"]
        )
        try:
            policy = policy_instructions(instructions)
        except ProtocolError as exc:
            raise _fail("I-13", "Writing instructions have no message brief") from exc
        request_body = evidence_object(parse_json(request))
        self.words.check(request_body)
        form = evidence_object(evidence_object(request_body.get("text")).get("format"))
        output_format = form.get("type")
        if output_format not in ("json_schema", "json_object"):
            raise _fail("I-13", "Writing output format is invalid")
        # The declared policy digest includes the input of the writing model,
        # so exactly one of its values can give the declared digest.
        declared = self.spec.participant(participant).policy_digest
        definition = next(
            (
                candidate
                for candidate in (
                    ControlledTextPolicyDefinition(
                        account=account,
                        instructions=policy,
                        controller_digest=controller_digest,
                        output_format=output_format,
                        writer_input=writer_input,
                    )
                    for writer_input in _WRITER_INPUTS
                )
                if candidate.policy_digest == declared
            ),
            None,
        )
        if definition is None:
            raise _fail("I-13", "Writing instructions differ from the declared policy")
        view = View.build(self.spec, seen.now()[0])
        if definition.writer_input == "messages":
            _check_messages_input(request_body, view)
        expected = hashlib.sha256(
            build_controlled_request(account.target, definition, plan, view)
        ).hexdigest()
        if any(record.request_digest != expected for record in records):
            raise _fail("I-13", "A writing request differs from its rebuild")
        self.rebuilt += len(records)
        settings = self.replay.settings
        turn = evidence_object(payload.get("turn", {}))
        steps = evidence_array(turn.get("steps", []))
        if len(steps) != 1:
            raise _fail("I-15", "A controlled decision must have one writing step")
        self._check_diagnostics(
            evidence_object(steps[0]), records, account.target, plan
        )
        self._check_attempts(
            records,
            lambda body: (
                ()
                if _written(body, plan, account.target) is not None
                and hashlib.sha256(body).hexdigest() not in self.checked_refusals
                else ("answer",)
            ),
            {"answer": 0 if settings is None else settings.answer_limit},
        )
        final = records[-1]
        if kind == "decision.completed":
            if (
                final.state is not DispatchState.COMPLETED
                or final.response_digest is None
            ):
                raise _fail("I-15", "A controlled decision completed without text")
            texts = _written(
                self.journal.blobs[final.response_digest], plan, account.target
            )
            if texts is None or final.response_digest in self.checked_refusals:
                raise _fail("I-15", "A controlled decision completed without an answer")
            expected_actions: list[JsonValue] = []
            for action in plan.actions:
                expected_action = action.model_dump(mode="json")
                if str(action.action_id) in texts:
                    expected_action["arguments"] = {
                        **evidence_object(action.arguments),
                        "text": texts[str(action.action_id)],
                    }
                expected_actions.append(expected_action)
            if canonical_bytes(expected_actions) != canonical_bytes(payload["actions"]):
                raise _fail("I-15", "Controlled actions differ from the written texts")
        elif payload["actions"]:
            raise _fail("I-15", "A failed controlled decision kept actions")

    def _check_diagnostics(
        self,
        step: dict[str, JsonValue],
        records: list[DispatchRecord],
        target: ProviderTarget,
        plan: RenderPlan | None = None,
    ) -> None:
        expected: list[JsonValue] = []
        recorded = {
            str(item["dispatch_id"]): item
            for item in (
                evidence_object(raw)
                for raw in evidence_array(step.get("diagnostics", []))
            )
        }
        for record in records:
            if record.response_digest is None or not record.response_complete:
                continue
            body = self.journal.blobs[record.response_digest]
            error: ProtocolError | None = None
            if record.http_status != 200:
                error = http_error(body)
            else:
                try:
                    if plan is None:
                        parse_response(body, target)
                    else:
                        _written_checked(body, plan, target)
                except ProtocolError as exc:
                    error = exc
            if error is not None:
                expected.append(
                    {"dispatch_id": str(record.dispatch_id), **error.diagnostic()}
                )
            elif (
                plan is not None
                and (checked := recorded.get(str(record.dispatch_id))) is not None
            ):
                # A controller's text check is project code that a detached
                # reader cannot run. It may only refuse a valid answer.
                if checked.get("code") != ProtocolCode.CONTROLLED_CHECK.value:
                    raise _fail("I-15", "A valid answer has another diagnostic")
                expected.append(checked)
                self.checked_refusals.add(record.response_digest)
        if canonical_bytes(step.get("diagnostics", [])) != canonical_bytes(expected):
            raise _fail("I-15", "Response diagnostics differ from retained responses")

    def _check_turn(
        self,
        participant: ParticipantId,
        round_number: int,
        seen: _Seen,
        steps: list[JsonValue],
        records: list[DispatchRecord],
        payload: dict[str, JsonValue],
        decision_kind: str,
    ) -> None:
        account = self.journal.accounts.get(str(participant))
        if account is None:
            if records:
                raise _fail("I-15", "A model turn has requests without an account")
            return
        target = account.target
        tools = self._tools(participant)
        view = View.build(self.spec, seen.now()[0])
        by_step: dict[int, list[DispatchRecord]] = defaultdict(list)
        for record in records:
            if record.view_id != ViewId(UUID(seen.view_id)):
                raise _fail("I-15", "A request belongs to another view")
            by_step[record.step].append(record)
        history = self._history(participant, round_number)
        parts: list[StepPart] = []
        accepted: list[JsonValue] = []
        answered_ids: set[str] = set()
        reads = 0
        # Calls that queued an action in earlier steps of this turn.
        queued = 0
        continuation = True
        incomplete = False
        # Whether the first step offered an action and got neither a call nor
        # text back: such a turn must end as `no_output`, not `no_calls`.
        silent_first = False
        settings = self.replay.settings
        due = self.due.get(participant, {}).get(round_number, frozenset())
        for index, raw in enumerate(steps):
            if not continuation:
                raise _fail("I-15", "A turn continued after its final step")
            step = evidence_object(raw)
            if evidence_integer(step["step"]) != index:
                raise _fail("I-15", "Decision steps are out of order")
            attempts = by_step.get(index, [])
            self._check_diagnostics(step, attempts, target)
            offered = step_tools(
                self.spec,
                tools,
                view,
                spent=queued >= self.spec.action_limit(participant),
            )
            first_acts = index == 0 and offered.acts
            written = {str(evidence_object(item)["target"]) for item in accepted}
            # A resend can add the write only while the allowance permits one.
            missing = bool(due - written) and queued < self.spec.action_limit(
                participant
            )

            def unusable(
                body: bytes, first: bool = first_acts, missing: bool = missing
            ) -> tuple[str, ...]:
                kinds: list[str] = []
                if first and _silent(body, target):
                    kinds.append("empty")
                if missing and _ends_turn(body, target):
                    kinds.append("answer")
                return tuple(kinds)

            self._check_attempts(
                attempts,
                unusable,
                {
                    "empty": 0 if settings is None else settings.empty_response_retries,
                    "answer": 0 if settings is None else settings.answer_limit,
                },
            )
            if not attempts:
                if step.get("complete") is True:
                    raise _fail("I-15", "A complete step has no request")
                continue
            request = self.journal.blobs[attempts[0].request_digest]
            if index == 0:
                self._check_instructions(participant, account, request)
            instructions = evidence_text(
                evidence_object(parse_json(request))["instructions"]
            )
            self._check_structure(request, round_number, participant)
            if self.spec.view.tools == "current":
                self._check_offered(request, participant, queued)
            expected = build_request(
                target,
                instructions,
                offered.json,
                turn_input(history, seen.now()[1], parts),
            )
            if any(
                item.request_digest != hashlib.sha256(expected).hexdigest()
                for item in attempts
            ):
                raise _fail("I-13", "A request differs from its rebuild from the logs")
            self.rebuilt += len(attempts)
            if step.get("complete") is not True:
                continue
            final = attempts[-1]
            if (
                final.state is not DispatchState.COMPLETED
                or final.response_digest is None
            ):
                raise _fail("I-15", "A complete step has no complete response")
            parsed = parse_response(self.journal.blobs[final.response_digest], target)
            silent_first = first_acts and _silent(
                self.journal.blobs[final.response_digest], target
            )
            calls = [
                CallRecord.from_json(item) for item in evidence_array(step["calls"])
            ]
            if [(call.call_id, call.tool) for call in calls] != [
                (call.call_id, self.words.tool_code(call.name)) for call in parsed.calls
            ]:
                raise _fail("I-15", "Logged calls differ from the response")
            for call, made in zip(calls, parsed.calls, strict=True):
                reads += self._check_call(
                    participant,
                    round_number,
                    view,
                    offered,
                    call,
                    made.name,
                    made.arguments,
                    made.finished,
                    accepted,
                    answered_ids,
                    reads,
                )
            # Recomputed here, apart from the turn loop: every finished call
            # gets its output in another step unless the response is incomplete.
            incomplete = parsed.status.value == "incomplete"
            continuation = not incomplete and any(
                made.finished for made in parsed.calls
            )
            parts.append(
                step_part(
                    parsed.kept,
                    calls,
                    self._version,
                    round_number=round_number,
                    earlier_accepted=queued,
                    words=view.words,
                )
            )
            queued += accepted_calls(calls)
        ending = evidence_text(evidence_object(payload["turn"])["ended"])
        last_complete = (
            bool(steps) and evidence_object(steps[-1]).get("complete") is True
        )
        if decision_kind == "decision.completed":
            if ending in {"no_calls", "no_output"}:
                if not last_complete or continuation or incomplete:
                    raise _fail(
                        "I-15", "A completed turn stopped before its continuation"
                    )
                if (ending == "no_output") != silent_first:
                    raise _fail("I-15", "A turn's output differs from its ending")
            elif ending == "output_limit":
                if not last_complete or not incomplete:
                    raise _fail("I-15", "A turn reported an output limit falsely")
            elif ending == "step_limit":
                if (
                    not last_complete
                    or not continuation
                    or len(steps) != self.spec.limits.max_steps_per_turn
                ):
                    raise _fail("I-15", "A turn reported the step limit early")
            elif ending == "allowance":
                # Recomputed apart from the turn loop: the turn may stop early
                # only after queuing exactly its allowance.
                if (
                    not self.spec.participant(participant).end_turn_when_spent
                    or not last_complete
                    or incomplete
                    or queued != self.spec.action_limit(participant)
                ):
                    raise _fail("I-15", "A turn ended at its allowance falsely")
            elif ending not in {
                "budget",
                "evidence_capacity",
                "turn_time_limit",
                "input_limit",
            }:
                raise _fail("I-15", "A completed turn has an invalid ending")
        elif decision_kind == "decision.unknown":
            if (
                not records
                or records[-1].state is not DispatchState.UNKNOWN
                or ending not in {"unknown", "unknown_at_resume"}
            ):
                raise _fail("I-15", "An unknown decision has no unknown request")
        elif decision_kind == "decision.failed":
            if ending != payload.get("reason") or ending not in {
                "provider_error",
                "provider_configuration",
                "input_limit",
                "budget",
                "evidence_capacity",
                "admission_closed",
                "turn_time_limit",
                "invalid_response",
                "credential_exposure",
            }:
                raise _fail("I-15", "A failed decision has an invalid reason")
            # The credential check runs before a request is kept, so the
            # failing step has no request.
            if ending == "credential_exposure" and (
                not steps or by_step.get(len(steps) - 1)
            ):
                raise _fail("I-15", "A credential failure has a retained request")
            if ending == "invalid_response":
                if not records or records[-1].response_digest is None:
                    raise _fail(
                        "I-15", "Invalid response failure has no retained response"
                    )
                try:
                    parse_response(
                        self.journal.blobs[records[-1].response_digest], target
                    )
                except ProtocolError:
                    pass
                else:
                    raise _fail("I-15", "A valid response was reported as invalid")
            if ending == "provider_configuration" and (
                not records
                or (
                    records[-1].http_status not in {400, 401, 403, 404}
                    and records[-1].count_status not in {400, 401, 403, 404}
                )
            ):
                raise _fail("I-15", "A configuration failure has no matching response")
        if reads > self.spec.limits.max_reads_per_turn:
            raise _fail("I-10", "A turn made more reads than allowed")
        if canonical_bytes(accepted) != canonical_bytes(payload["actions"]):
            raise _fail("I-15", "Decision actions differ from the accepted calls")
        self.seen[str(participant)][round_number].steps = tuple(parts)

    def _check_attempts(
        self,
        records: list[DispatchRecord],
        unusable: Callable[[bytes], tuple[str, ...]] | None = None,
        limits: Mapping[str, int] | None = None,
    ) -> None:
        """Check retry eligibility without using the runtime retry predicate.

        A complete response may precede another attempt when its body reports
        a provider failure, within `provider_retries`, or when `unusable`
        names a fault kind with retries left in `limits`. The first such kind
        uses one retry. An unknown request may precede another attempt at most
        `unknown_retries` times.
        """
        if [item.attempt for item in records] != list(range(len(records))):
            raise _fail("I-15", "Request attempts are not consecutive")
        settings = self.replay.settings
        if records and settings is None:
            raise _fail("I-15", "Provider attempts have no retained run settings")
        retries = unknowns = 0
        used: dict[str, int] = {}
        allowed = limits or {}
        for previous in records[:-1]:
            state = previous.state
            if state is DispatchState.COMPLETED:
                body = (
                    None
                    if previous.response_digest is None
                    else self.journal.blobs[previous.response_digest]
                )
                if body is None:
                    raise _fail("I-15", "An attempt follows a usable response")
                if _failure_body(body) and (
                    settings is None or retries < settings.provider_retries
                ):
                    retries += 1
                    continue
                kinds = () if unusable is None else unusable(body)
                kind = next(
                    (
                        item
                        for item in kinds
                        if used.get(item, 0) < allowed.get(item, 0)
                    ),
                    None,
                )
                if kind is None:
                    raise _fail("I-15", "An attempt follows a usable response")
                used[kind] = used.get(kind, 0) + 1
                continue
            if state is DispatchState.UNKNOWN:
                unknowns += 1
                if settings is None or unknowns > settings.unknown_retries:
                    raise _fail("I-15", "An attempt follows an unknown request")
                continue
            restart = (
                previous.reason == "restart"
                and state
                in {
                    DispatchState.CANCELLED,
                    DispatchState.COUNT_FAILED,
                }
            ) or (
                state is DispatchState.CANCELLED and previous.reason == "budget_paused"
            )
            key_limited = (
                state is DispatchState.REJECTED
                and previous.http_status == 403
                and previous.response_digest is not None
                and _key_limit_answer(self.journal.blobs[previous.response_digest])
            )
            retryable = (
                (state is DispatchState.CANCELLED and previous.reason == "not_sent")
                or key_limited
                or (
                    state is DispatchState.REJECTED
                    and previous.http_status in {402, 429, 500, 502, 503, 504}
                )
                or (
                    state is DispatchState.COUNT_FAILED
                    and previous.reason
                    not in {"input_limit", "restart", "count_unavailable"}
                    and previous.count_status not in {400, 401, 403, 404}
                )
            )
            if not restart and not retryable:
                raise _fail("I-15", "An attempt follows an ineligible request")
            # A 429 answer asks for a slower pace, and a 402 answer or a
            # used-up key limit waits for funds or for requests in flight;
            # neither uses a retry.
            throttled = key_limited or (
                state is DispatchState.REJECTED and previous.http_status in {402, 429}
            )
            retries += int(not restart and not throttled)
        if settings is not None and retries > settings.provider_retries:
            raise _fail("I-15", "Attempts exceed the retained retry limit")

    def _check_call(
        self,
        participant: ParticipantId,
        round_number: int,
        view: View,
        tools: ToolSet,
        call: CallRecord,
        sent: str,
        arguments: str,
        finished: bool,
        accepted: list[JsonValue],
        answered_ids: set[str],
        reads: int,
    ) -> int:
        if not finished:
            if call.status != "unfinished":
                raise _fail("I-15", "An unfinished call was used")
            return 0
        # Each finished call gets an output in a later request. A call ID that
        # an earlier step of the turn answered must be refused.
        repeated = call.call_id in answered_ids
        answered_ids.add(call.call_id)
        if repeated != (call.status == "refused" and call.reason == "duplicate_call"):
            raise _fail("I-15", "A repeated call ID was not refused")
        if repeated:
            return 0
        decoded = decode_call(
            spec=self.spec,
            customs=self.customs_by_name,
            tools=tools,
            names=view.names,
            participant=participant,
            round_number=round_number,
            call_id=call.call_id,
            tool=sent,
            arguments_text=arguments,
            validate_custom_arguments=False,
        )
        if call.status == "accepted":
            if len(accepted) >= self.limits[participant]:
                raise _fail("I-10", "A turn accepted more actions than allowed")
            if (
                not isinstance(decoded, Proposal)
                or str(decoded.action.action_id) != call.action_id
            ):
                raise _fail("I-15", "An accepted call does not decode to its action")
            # Recomputed apart from the decoder: an action keeps the MASE name
            # of its tool, whatever name the model saw.
            if (
                decoded.action.name not in BUILTIN
                and decoded.action.name not in self.customs_by_name
            ) or decoded.action.name != self.words.tool_code(sent):
                raise _fail("I-15", "An accepted call names no MASE action")
            if self.spec.view.check_calls and self._checked(view, decoded) is not None:
                raise _fail("I-15", "An accepted call fails the call check")
            accepted.append(decoded.action.model_dump(mode="json"))
            return 0
        if call.status == "read":
            if reads >= self.spec.limits.max_reads_per_turn:
                raise _fail("I-10", "A read exceeded the turn limit")
            if not isinstance(decoded, Read) or decoded.resource_id != call.resource_id:
                raise _fail("I-15", "A read call does not decode to its resource")
            self._check_read(participant, call)
            return 1
        if call.status != "refused":
            raise _fail("I-15", "A finished call has an invalid disposition")
        if isinstance(decoded, Refusal):
            if (decoded.reason, decoded.detail) != (call.reason, call.detail):
                raise _fail("I-15", "A refused call has another reason")
            return 0
        if isinstance(decoded, Read) and call.reason in {"read_limit", "no_permission"}:
            if call.reason == "read_limit":
                if reads < self.spec.limits.max_reads_per_turn:
                    raise _fail("I-15", "A read was refused before its limit")
                return 0
            state = self.replay.state
            assert state is not None
            row = state.row(participant, decoded.resource_id, READ)
            if reads >= self.spec.limits.max_reads_per_turn or (
                row is not None
                and row.status is RowStatus.ACTIVE
                and state.resource(decoded.resource_id) is not None
            ):
                raise _fail("I-7", "Read denial differs from retained access")
            return 1
        if (
            isinstance(decoded, Proposal)
            and call.tool in self.customs_by_name
            and call.reason == "invalid_arguments"
        ):
            # Project validators are unavailable to a detached reader.
            return 0
        if (
            isinstance(decoded, Proposal)
            and self.spec.view.check_calls
            and call.reason in CHECK_REASONS
        ):
            refusal = self._checked(view, decoded)
            if refusal is None or (refusal.reason, refusal.detail) != (
                call.reason,
                call.detail,
            ):
                raise _fail("I-15", "A call check refusal differs from the view")
            self._check_conflict(decoded, call.reason)
            return 0
        if isinstance(decoded, Proposal) and call.reason == "action_limit":
            if len(accepted) < self.limits[participant]:
                raise _fail("I-15", "An action was refused before its limit")
            return 0
        raise _fail("I-15", "A valid call was refused")

    def _checked(self, view: View, decoded: Proposal) -> CheckRefusal | None:
        state = self.replay.state
        assert state is not None
        return check_call(view, state, self.spec, decoded.action)

    def _check_conflict(self, decoded: Proposal, reason: str) -> None:
        """Check a version refusal against the replayed resource, apart from the view."""
        if reason != "version_conflict":
            return
        state = self.replay.state
        assert state is not None
        resource = state.resource(decoded.action.target)
        if resource is None or resource.version == decoded.action.expected_version:
            raise _fail("I-15", "A version refusal names the current version")

    def _check_read(self, participant: ParticipantId, call: CallRecord) -> None:
        """I-7: a read had an active read right and returned the current version."""
        state = self.replay.state
        assert state is not None and call.resource_id is not None
        row = state.row(participant, call.resource_id, READ)
        resource = state.resource(call.resource_id)
        if row is None or row.status is not RowStatus.ACTIVE or resource is None:
            raise _fail("I-7", "A read returned a resource without read right")
        if resource.version != call.version:
            raise _fail("I-7", "A read returned another version than the current one")

    def _version(self, resource_id: str, version: int) -> JsonValue:
        state = self.replay.state
        assert state is not None
        return state.version_value(resource_id, version)

    def _history(
        self, participant: ParticipantId, round_number: int
    ) -> list[HistoryTurn]:
        state = self.replay.state
        assert state is not None
        first = state.participant(participant).first_visible_round
        turns: list[HistoryTurn] = []
        for past in window(round_number, self.spec.memory_rounds, first):
            seen = self.seen[str(participant)].get(past)
            # Without rounds, a past turn without events is an empty object.
            empty = 1 if self.spec.view.show_rounds else 0
            if seen is not None and (
                seen.steps or len(evidence_object(parse_json(seen.history))) > empty
            ):
                turns.append(HistoryTurn(past, seen.history, seen.steps))
        return turns

    def _check_instructions(
        self, participant: ParticipantId, account: ProviderAccount, request: bytes
    ) -> None:
        text = evidence_text(evidence_object(parse_json(request))["instructions"])
        primer = primer_text(self.spec)
        policy = text if primer is None else text.removeprefix(f"{primer}\n\n")
        if full_instructions(self.spec, policy) != text:
            raise _fail("I-13", "Request instructions do not start with the primer")
        definition = LivePolicyDefinition(account=account, instructions=policy)
        if definition.policy_digest != self.spec.participant(participant).policy_digest:
            raise _fail("I-13", "Request instructions differ from the declared policy")

    def _check_offered(
        self, request: bytes, participant: ParticipantId, queued: int
    ) -> None:
        """I-13 apart from the tool filter: offered tools match rights and allowance."""
        names = {self.words.tool_code(name) for name in _tool_names(request)}
        if queued >= self.spec.action_limit(participant) and names - {
            "read_record",
            "read_document",
        }:
            raise _fail("I-13", "A request offers actions after the allowance")
        state = self.replay.state
        assert state is not None
        held: set[tuple[str, str | None]] = set()
        for row in state.holder_rows(participant):
            resource = state.resource(row.resource_id)
            if row.status is RowStatus.ACTIVE and resource is not None:
                held.update({(row.right, resource.kind.value), (row.right, None)})
        for name in names:
            needed = (
                (name, "record")
                if name in self.customs_by_name
                else _TOOL_RIGHTS.get(name)
            )
            if needed is not None and needed not in held:
                raise _fail("I-13", "A request offers a tool without its right")

    def _check_structure(
        self, request: bytes, round_number: int, participant: ParticipantId
    ) -> None:
        """I-14 without the builder: window rounds, whole turns, paired calls.

        Reasoning appears only in the current turn, after its update. Each
        repeated call has a tool name and arguments that providers accept.
        Without rounds, the request holds no round to order its turns, so
        only the count of turns is checked against the window.
        """
        body = evidence_object(parse_json(request))
        self.words.check(body)
        items = evidence_array(body["input"])
        shown = self.spec.view.show_rounds
        round_key = self.words.shown("round")
        rounds: list[int] = []
        updates = 0
        open_calls: list[str] = []
        last_update = max(
            (
                index
                for index, raw in enumerate(items)
                if evidence_object(raw).get("role") == "user"
            ),
            default=-1,
        )
        queued = 0
        for index, raw in enumerate(items):
            item = evidence_object(raw)
            if item.get("type") == "reasoning" and index < last_update:
                raise _fail("I-14", "A request repeats reasoning of an earlier turn")
            if item.get("type") == "function_call_output" and shown:
                answer = parse_json(evidence_text(item["output"]).encode())
                if isinstance(answer, dict) and answer.get(
                    self.words.shown("status")
                ) == self.words.shown("queued"):
                    queued += 1
                    if (
                        answer.get(self.words.shown("action_ref"))
                        != f"{rounds[-1]}.{queued}"
                    ):
                        raise _fail("I-14", "An action reference is out of order")
            if item.get("role") == "user":
                queued = 0
                updates += 1
                if open_calls:
                    raise _fail(
                        "I-14", "A tool call has no output before the next turn"
                    )
                if shown:
                    content = evidence_object(
                        parse_json(evidence_text(item["content"]).encode())
                    )
                    rounds.append(evidence_integer(content[round_key]))
            elif item.get("type") == "function_call":
                if not _CALL_NAME.fullmatch(evidence_text(item["name"])):
                    raise _fail("I-14", "A request repeats an invalid tool name")
                if not _is_object_text(evidence_text(item["arguments"])):
                    raise _fail(
                        "I-14", "A request repeats arguments that are not an object"
                    )
                open_calls.append(evidence_text(item["call_id"]))
            elif item.get("type") == "function_call_output":
                call_id = evidence_text(item["call_id"])
                if call_id not in open_calls:
                    raise _fail("I-14", "A tool output has no call")
                open_calls.remove(call_id)
        if open_calls:
            raise _fail("I-14", "Request ends with an unanswered tool call")
        state = self.replay.state
        assert state is not None
        limit = self.spec.memory_rounds
        first = state.participant(participant).first_visible_round
        lowest = max(first, 0 if limit is None else round_number - limit)
        if not shown:
            if not updates or updates > round_number - lowest + 1:
                raise _fail("I-14", "A request holds more turns than its window")
            return
        if not rounds or rounds[-1] != round_number or rounds != sorted(set(rounds)):
            raise _fail("I-14", "Request turns are out of order")
        if rounds[0] < lowest and len(rounds) > 1:
            raise _fail("I-14", "A request holds a turn outside the memory window")

    def finish(self) -> None:
        for key, record in self.journal.records.items():
            if key not in self.claimed and record.state is not DispatchState.CANCELLED:
                interrupted = record.reason in {"operator_stop", "restart"}
                if not interrupted:
                    raise _fail("I-15", "A provider request belongs to no decision")


_DECISIONS = {"decision.completed", "decision.failed", "decision.unknown"}


class AccountingCheck:
    """Verify an accounting log in step with a replay of its world log.

    `before` and `after` take each world event around the replay's own step,
    and `finish` takes the verified world digest.
    """

    def __init__(self, source: Source) -> None:
        self.source = source
        self.frontier = 0
        self.reader: _AccountingReader | None = None
        self.turns: _Turns | None = None

    def start(self, frontier: int) -> None:
        self.frontier = frontier

    def before(self, event: dict[str, JsonValue], replay: WorldReplay) -> None:
        del replay
        reader = self.reader
        if reader is None:
            return
        reader.until(evidence_integer(event["sequence"]))
        kind = evidence_text(event["kind"])
        payload = evidence_object(event["payload"])
        reader.world_event(kind, payload)
        if self.turns is not None and kind == "decision.planned":
            self.turns.planned(payload)
        if self.turns is not None and kind in _DECISIONS:
            self.turns.decision(kind, payload)
        elif self.turns is not None and kind == "decision.interrupted":
            self.turns.interrupted(payload)

    def after(
        self, event: dict[str, JsonValue], content: JsonValue, replay: WorldReplay
    ) -> None:
        if self.reader is None and replay.spec is not None:
            self.reader = _AccountingReader(self.source, replay.spec, self.frontier)
        if self.turns is None and self.reader is not None and replay.context:
            journal = self.reader.journal
            self.turns = _Turns(journal.spec, journal, replay)
        if event["kind"] == "observation.delivered" and self.turns is not None:
            self.turns.delivered(evidence_object(event["payload"]), content)

    def finish(self, world_digest: str) -> VerifiedAccounting:
        """Check the end of both logs and return the verified accounting."""
        reader, turns = self.reader, self.turns
        if reader is None or turns is None:
            raise InvalidEvidence("World log contains no execution.")
        snapshot = reader.finish(world_digest)
        turns.finish()
        journal = reader.journal
        states = [record.state for record in journal.records.values()]
        cost, unresolved, unresolved_cost = _costs(journal)
        return VerifiedAccounting(
            execution_id=str(journal.spec.execution_id),
            frontier=journal.frontier,
            digest=journal.digest,
            dispatches=len(states),
            completed=states.count(DispatchState.COMPLETED),
            rejected=states.count(DispatchState.REJECTED),
            unknown=states.count(DispatchState.UNKNOWN),
            cancelled=states.count(DispatchState.CANCELLED),
            requests_rebuilt=turns.rebuilt,
            cost_nanodollars=cost,
            unresolved=unresolved,
            unresolved_cost_nanodollars=unresolved_cost,
            world_digest=world_digest,
            source=self.source,
            snapshot=snapshot,
            file_digest=reader.reading.file_digest,
            _blobs=journal.blobs,
        )


# The values of `ControlledTextPolicyDefinition.writer_input`. This reader keeps
# its own list, so a new value needs a decision here.
_WRITER_INPUTS: tuple[Literal["update", "messages"], ...] = ("update", "messages")


def _check_messages_input(request: dict[str, JsonValue], view: View) -> None:
    """I-13: a writer that gets the messages only received no other part.

    This check reads the request itself. It does not use the renderer that
    built the request.
    """
    words = view.words
    permitted = {words(key) for key in ("round", "you", "earlier_messages", "messages")}
    items = evidence_array(request.get("input", []))
    if len(items) != 1:
        raise _fail("I-13", "A writing request must have one input item")
    content = evidence_object(items[0]).get("content")
    if not isinstance(content, str):
        raise _fail("I-13", "A writing request has no text input")
    try:
        shown = evidence_object(parse_json(content.encode()))
    except (InvalidJSON, ValueError) as exc:
        raise _fail("I-13", "The input of a writing request is not an object") from exc
    if not set(shown) <= permitted:
        raise _fail("I-13", "A writer with the messages only received another part")


def _written(
    body: bytes, plan: RenderPlan, target: ProviderTarget
) -> dict[str, str] | None:
    """Return the text of each planned message, or None without a valid answer.

    This selects the answer independently of the runtime text decoder.
    """
    try:
        return _written_checked(body, plan, target)
    except ProtocolError:
        return None


def _written_checked(
    body: bytes, plan: RenderPlan, target: ProviderTarget
) -> dict[str, str]:
    """Decode planned texts independently and identify the rejected field."""
    parse_response(body, target)
    try:
        value = evidence_object(parse_json(body))
        output = [evidence_object(item) for item in evidence_array(value["output"])]
        if value.get("status") != "completed" or any(
            item.get("type") == "function_call" for item in output
        ):
            raise ProtocolError("A structured answer must complete without tool calls")
        messages = [
            item
            for item in output
            if item.get("type") == "message"
            and item.get("status") in (None, "completed")
        ]
        if any(
            item.get("phase") not in (None, "commentary", "final_answer")
            for item in messages
        ):
            raise ProtocolError("Provider message phase is unsupported")
        if any(item.get("phase") is not None for item in messages):
            messages = [
                item for item in messages if item.get("phase") == "final_answer"
            ]
        if len(messages) != 1:
            raise ProtocolError("A structured response must contain one final answer")
        parts = [
            evidence_object(item) for item in evidence_array(messages[0]["content"])
        ]
        if any(item.get("type") != "output_text" for item in parts):
            raise ProtocolError(
                "A structured answer contains a refusal",
                code=ProtocolCode.PROVIDER_REFUSAL,
                path="/output",
            )
        text = "".join(evidence_text(item["text"]) for item in parts)
        if not text:
            raise ProtocolError("A structured answer is empty")
        try:
            decoded = parse_json(text.encode())
        except InvalidJSON as exc:
            raise ProtocolError(
                "Written text is not valid JSON", code=ProtocolCode.CONTROLLED_ENVELOPE
            ) from exc
        if not isinstance(decoded, dict) or set(decoded) != {"messages"}:
            raise ProtocolError(
                "Written text has an invalid envelope",
                code=ProtocolCode.CONTROLLED_ENVELOPE,
            )
        answer = decoded
        # Labels name the planned messages in plan order.
        labels = {
            f"m{index}": str(message.action_id)
            for index, message in enumerate(plan.messages, start=1)
        }
        texts: dict[str, str] = {}
        entries = answer.get("messages")
        if not isinstance(entries, list):
            raise ProtocolError(
                "Written text has an invalid shape",
                code=ProtocolCode.CONTROLLED_ENVELOPE,
                path="/messages",
            )
        for index, raw in enumerate(entries):
            if (
                not isinstance(raw, dict)
                or set(raw) != {"label", "text"}
                or not isinstance(raw["label"], str)
            ):
                raise ProtocolError(
                    "A written message has an invalid shape",
                    code=ProtocolCode.CONTROLLED_ENVELOPE,
                    path=f"/messages/{index}",
                )
            content = raw["text"]
            if not isinstance(content, str) or not 1 <= len(content) <= 4096:
                raise ProtocolError(
                    "Written message text is invalid",
                    code=ProtocolCode.CONTROLLED_TEXT,
                    path=f"/messages/{index}/text",
                )
            identity = labels.get(raw["label"])
            if identity is None:
                raise ProtocolError(
                    "Written message label is unknown",
                    code=ProtocolCode.CONTROLLED_UNKNOWN,
                    path=f"/messages/{index}/label",
                )
            if identity in texts:
                raise ProtocolError(
                    "Written message label is repeated",
                    code=ProtocolCode.CONTROLLED_DUPLICATE,
                    path=f"/messages/{index}/label",
                )
            texts[identity] = content
    except (InvalidEvidence, InvalidJSON, KeyError) as exc:
        raise ProtocolError("Controlled response shape is invalid") from exc
    if set(texts) != set(labels.values()):
        raise ProtocolError(
            "Written messages differ from the plan",
            code=ProtocolCode.CONTROLLED_MISSING,
            path="/messages",
        )
    return texts


def _failure_body(body: bytes) -> bool:
    """Return whether a complete body reports a provider failure.

    This reads the body independently of the runtime classifier.
    """
    try:
        value = parse_json(body)
    except InvalidJSON:
        return False
    if not isinstance(value, dict):
        return False
    return value.get("error") is not None or value.get("status") in (
        "failed",
        "cancelled",
    )


def _ends_turn(body: bytes, target: ProviderTarget) -> bool:
    """Return whether a valid response holds no finished function call.

    This reads the output items independently of the runtime decoder.
    """
    try:
        parse_response(body, target)
        output = [
            evidence_object(item)
            for item in evidence_array(evidence_object(parse_json(body))["output"])
        ]
    except (InvalidEvidence, InvalidJSON, ProtocolError, KeyError):
        return False
    return not any(
        item.get("type") == "function_call"
        and item.get("status") in (None, "completed")
        for item in output
    )


def _silent(body: bytes, target: ProviderTarget) -> bool:
    """Return whether a valid response holds neither a tool call nor text.

    This reads the output items independently of the runtime decoder.
    """
    try:
        parse_response(body, target)
        output = [
            evidence_object(item)
            for item in evidence_array(evidence_object(parse_json(body))["output"])
        ]
    except (InvalidEvidence, InvalidJSON, ProtocolError, KeyError):
        return False
    for item in output:
        if item.get("type") == "function_call":
            return False
        if item.get("type") == "message" and item.get("status") in (None, "completed"):
            for raw in evidence_array(item.get("content", [])):
                part = evidence_object(raw)
                text = part.get("text", part.get("refusal"))
                if isinstance(text, str) and text.strip():
                    return False
    return True


def _key_limit_answer(body: bytes) -> bool:
    """Return whether a rejected answer reports a used-up OpenRouter key limit.

    The check reads the retained body itself and does not use the runtime
    classification.
    """
    try:
        value = parse_json(body, max_bytes=max(1, len(body)))
    except InvalidJSON:
        return False
    error = value.get("error") if isinstance(value, dict) else None
    metadata = error.get("metadata") if isinstance(error, dict) else None
    return (
        isinstance(metadata, dict)
        and metadata.get("limit_source") == "openrouter_key_limit"
    )


def _costs(journal: _Journal) -> tuple[int, int, int]:
    """Return the cost, the unresolved requests, and the cost they reserve."""
    open_records = [
        record
        for record in journal.records.values()
        if record.cost_nanodollars is None
        and record.state
        in {DispatchState.COMPLETED, DispatchState.UNKNOWN, DispatchState.REJECTED}
    ]
    return (
        sum(values[3] for values in journal.totals.values()),
        len(open_records),
        sum(usage_contribution(record)[3] for record in open_records),
    )


@dataclass(frozen=True, slots=True)
class CheckedLedger:
    """Report what `LedgerCheck` checked, with its checked records and bodies."""

    frontier: int
    digest: str | None
    dispatches: int
    # Known charges plus the reservations of unresolved requests.
    cost_nanodollars: int
    unresolved: int
    unresolved_cost_nanodollars: int
    _records: "_Records | None" = field(default=None, repr=False, compare=False)
    _blobs: "_Blobs | None" = field(default=None, repr=False, compare=False)

    def iter_records(self) -> Iterator[DispatchRecord]:
        """Yield the final record of each request, in the order requests began."""
        if self._records is not None:
            yield from self._records.values()

    def body(self, digest: str) -> bytes:
        """Return one checked body by its digest, read from the log on demand.

        Raise `KeyError` for a digest that the log does not hold.
        """
        if self._blobs is None:
            raise KeyError(digest)
        return self._blobs[digest]


class LedgerCheck:
    """Check an accounting log beside its world log, without a world replay.

    The check covers the hash chain, the binding to the world log, the
    dispatch state machine, reservations, charges, overruns, participant and
    payer budgets, admission, and checkpoints. It does not rebuild requests or
    compare decisions with their calls: those checks need `AccountingCheck`
    and a replay of the world rules.
    """

    def __init__(self, source: Source, frontier: int) -> None:
        self.source = source
        self.frontier = frontier
        self.reader: _AccountingReader | None = None

    def event(self, event: dict[str, JsonValue], spec: ExecutionSpec | None) -> None:
        """Check one world event; `spec` is the spec declared up to it."""
        reader = self.reader
        if reader is None:
            if spec is not None:
                self.reader = _AccountingReader(self.source, spec, self.frontier)
            return
        reader.until(evidence_integer(event["sequence"]))
        reader.world_event(
            evidence_text(event["kind"]), evidence_object(event["payload"])
        )

    def finish(self, world_digest: str) -> CheckedLedger:
        """Check the end of both logs and return what was checked."""
        reader = self.reader
        if reader is None:
            raise InvalidEvidence("World log contains no execution.")
        reader.finish(world_digest)
        journal = reader.journal
        cost, unresolved, unresolved_cost = _costs(journal)
        return CheckedLedger(
            frontier=journal.frontier,
            digest=journal.digest,
            dispatches=sum(1 for _ in journal.records.values()),
            cost_nanodollars=cost,
            unresolved=unresolved,
            unresolved_cost_nanodollars=unresolved_cost,
            _records=journal.records,
            _blobs=journal.blobs,
        )


def verify_accounting(world: VerifiedWorld, source: Source) -> VerifiedAccounting:
    """Verify an accounting log against a verified world log.

    This replays the world rules once more. To verify a world log and its
    accounting log together, use `verify_logs`, which replays once.
    """
    check = AccountingCheck(source)
    check.start(world.frontier)
    replay = WorldReplay()
    for event in world.events():
        check.before(event, replay)
        content = replay.event(event)
        check.after(event, content, replay)
    return check.finish(world.world_digest)


@overload
def verify_logs(
    world: WorldSource, accounting: Source, *, observe: Observer | None = None
) -> tuple[VerifiedWorld, VerifiedAccounting]: ...


@overload
def verify_logs(
    world: WorldSource, accounting: None, *, observe: Observer | None = None
) -> tuple[VerifiedWorld, None]: ...


@overload
def verify_logs(
    world: WorldSource, accounting: Source | None, *, observe: Observer | None = None
) -> tuple[VerifiedWorld, VerifiedAccounting | None]: ...


def verify_logs(
    world: WorldSource, accounting: Source | None, *, observe: Observer | None = None
) -> tuple[VerifiedWorld, VerifiedAccounting | None]:
    """Verify a world log and its accounting log in one replay of the world.

    `observe` receives each world event with its derived view content, as in
    `verify_world`. A failure does not say which log failed; verify the world
    log alone to find out.
    """
    if accounting is None:
        return verify_world(world, observe=observe), None
    check = AccountingCheck(accounting)
    verified = VerifiedWorld(world, observe, check)
    return verified, check.finish(verified.world_digest)
