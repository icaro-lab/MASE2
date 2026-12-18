"""Verify streamed world logs without opening an execution database.

A world log is JSON Lines. The first line names the format, execution, and
frontier. Each later line is one hash-linked event. The hash of the final event
is the world digest, which binds every event and the frozen state.
"""

import hashlib
import itertools
import os
from collections.abc import Callable, Generator, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

from mase.capacity import EFFECT_PART_KIND, MAX_EVENT_BYTES
from mase.declaration import DeclarationReader
from mase.encoding import InvalidJSON, JsonValue, canonical_bytes, parse_json
from mase.evidence_types import (
    WORLD_FORMAT,
    WORLD_FORMAT_VERSION,
    InvalidEvidence,
    VerificationResult,
    check_evidence_fields,
    evidence_array,
    evidence_integer,
    evidence_object,
    evidence_text,
)
from mase.schemas import ExecutionId, ExecutionSpec
from mase.verify.world import ReplayItem, ReplayListener, verify_events

# One line holds an event payload plus its fixed-size chain fields.
MAX_LINE_BYTES = MAX_EVENT_BYTES + 4096
# A later read yields events only after it reaches a hash recorded during
# verification. This interval bounds the events held before that check.
MARK_INTERVAL = 256
_HASH_START = len(b'{"event_hash":"')
_HASH_END = _HASH_START + 64
_BODY_START = _HASH_END + len(b'",')

type WorldSource = Path | bytes
type FileIdentity = tuple[int, int, int, int]


def _identity(stream: BinaryIO) -> FileIdentity:
    info = os.fstat(stream.fileno())
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _raw_lines(
    source: WorldSource, identity: FileIdentity | None, observed: list[FileIdentity]
) -> Iterator[bytes]:
    """Yield lines from bytes, or from one open file whose identity stays fixed."""
    if isinstance(source, bytes):
        start = 0
        while start < len(source):
            end = source.find(b"\n", start)
            if end < 0:
                raise InvalidEvidence("Evidence log must end each line with a newline.")
            yield source[start : end + 1]
            start = end + 1
        return
    with source.open("rb") as stream:
        before = _identity(stream)
        if identity is not None and before != identity:
            raise InvalidEvidence("Evidence log changed after verification.")
        while line := stream.readline(MAX_LINE_BYTES + 1):
            yield line
        if _identity(stream) != before:
            raise InvalidEvidence("Evidence log changed while it was read.")
        observed.append(before)


def file_digest(path: Path) -> tuple[str, FileIdentity]:
    """Return the SHA-256 digest of a file and its identity while it was read."""
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        before = _identity(stream)
        while chunk := stream.read(1024 * 1024):
            hasher.update(chunk)
        if _identity(stream) != before:
            raise InvalidEvidence("Evidence log changed while it was read.")
    return hasher.hexdigest(), before


def copied_identity(path: Path, expected: str) -> FileIdentity:
    """Return the identity of a copy whose bytes have the digest `expected`."""
    found, identity = file_digest(path)
    if found != expected:
        raise InvalidEvidence("A copied evidence log differs from the verified log.")
    return identity


def read_located(source: WorldSource, offset: int, length: int) -> bytes:
    """Return the bytes at one offset of a log. The caller checks the content."""
    if isinstance(source, bytes):
        return source[offset : offset + length]
    with source.open("rb") as stream:
        stream.seek(offset)
        return stream.read(length)


def line_hash(line: bytes) -> str:
    """Return the event hash of one canonical event line.

    The event hash is the first key of a canonical event, so the unsigned event
    is the line without that field. Raise InvalidEvidence when the stated hash
    differs from the bytes.
    """
    body = line[:-1]
    if body[:_HASH_START] != b'{"event_hash":"' or body[_HASH_END:_BODY_START] != b'",':
        raise InvalidEvidence("Event line is not in canonical form.")
    computed = hashlib.sha256(b"{" + body[_BODY_START:]).hexdigest()
    if body[_HASH_START:_HASH_END] != computed.encode("ascii"):
        raise InvalidEvidence("Event line digest differs from its content.")
    return computed


def parse_line(line: bytes) -> dict[str, JsonValue]:
    """Parse one bounded event line."""
    return _parse(line)


def _parse(line: bytes) -> dict[str, JsonValue]:
    if len(line) > MAX_LINE_BYTES or not line.endswith(b"\n"):
        raise InvalidEvidence("Evidence log line exceeds its limit or lacks a newline.")
    try:
        return evidence_object(parse_json(line[:-1], max_bytes=MAX_LINE_BYTES))
    except InvalidJSON as exc:
        raise InvalidEvidence("Evidence log line is not valid bounded JSON.") from exc


@dataclass(frozen=True, slots=True)
class LogSnapshot:
    """Identify the exact log bytes that one verification read."""

    header: bytes
    frontier: int
    marks: tuple[tuple[int, str], ...]
    identity: FileIdentity | None


class LogReading:
    """Read one JSON Lines log once and record what later reads must match."""

    def __init__(
        self,
        source: WorldSource,
        log_format: str,
        version: int,
        header_fields: set[str],
    ) -> None:
        self.source = source
        self.header: dict[str, JsonValue] = {}
        self._format = log_format
        self._version = version
        self._fields = header_fields
        self._digest = hashlib.sha256()
        self._header_line = b""
        self._marks: list[tuple[int, str]] = []
        self._observed: list[FileIdentity] = []
        self._last: tuple[int, str] | None = None
        # Byte offset and length of the event line that `events` yielded last.
        self.position: tuple[int, int] = (0, 0)

    def events(self) -> Iterator[dict[str, JsonValue]]:
        lines = _raw_lines(self.source, None, self._observed)
        first = next(lines, None)
        if first is None:
            raise InvalidEvidence("Evidence log is empty.")
        self._digest.update(first)
        self._header_line = first
        self.header = _parse(first)
        check_evidence_fields(self.header, self._fields)
        if canonical_bytes(self.header) + b"\n" != first:
            raise InvalidEvidence("Evidence log header is not in canonical form.")
        if (
            self.header["format"] != self._format
            or type(self.header["version"]) is not int
            or self.header["version"] != self._version
        ):
            raise InvalidEvidence("Evidence log format is unsupported.")
        sequence = 0
        previous = "0" * 64
        offset = len(first)
        for line in lines:
            self._digest.update(line)
            self.position = (offset, len(line))
            offset += len(line)
            event = _parse(line)
            sequence += 1
            if (
                event.get("sequence") != sequence
                or event.get("previous_hash") != previous
            ):
                raise InvalidEvidence("Evidence log hash chain is broken.")
            self._last = (sequence, line_hash(line))
            previous = self._last[1]
            if sequence % MARK_INTERVAL == 0:
                self._marks.append(self._last)
            yield event

    @property
    def frontier(self) -> int:
        return evidence_integer(self.header["frontier"])

    @property
    def file_digest(self) -> str:
        return self._digest.hexdigest()

    def snapshot(self) -> LogSnapshot:
        """Return the identity of a completely read log."""
        if self._last is None:
            raise InvalidEvidence("Evidence log contains no events.")
        marks = self._marks
        if not marks or marks[-1] != self._last:
            marks = [*marks, self._last]
        return LogSnapshot(
            self._header_line,
            self._last[0],
            tuple(marks),
            self._observed[0] if self._observed else None,
        )


def checked_events(
    source: WorldSource, snapshot: LogSnapshot
) -> Iterator[dict[str, JsonValue]]:
    """Yield events of a verified log only after their bytes match the snapshot.

    Each event joins the hash chain, and events are held until the chain
    reaches a hash recorded during verification.
    """
    lines = _raw_lines(source, snapshot.identity, [])
    if next(lines, None) != snapshot.header:
        raise InvalidEvidence("Evidence log header changed after verification.")
    marks = dict(snapshot.marks)
    held: list[dict[str, JsonValue]] = []
    previous = "0" * 64
    sequence = 0
    for line in lines:
        current = line_hash(line)
        event = _parse(line)
        sequence += 1
        if event.get("sequence") != sequence or event.get("previous_hash") != previous:
            raise InvalidEvidence("Evidence log chain changed after verification.")
        previous = current
        held.append(event)
        mark = marks.get(sequence)
        if mark is not None:
            if mark != current:
                raise InvalidEvidence("Evidence log changed after verification.")
            yield from held
            held.clear()
    if sequence != snapshot.frontier or held:
        raise InvalidEvidence("Evidence log length changed after verification.")


# Events whose effects can continue in `effects.part` events.
_PARTED_KINDS = frozenset({"world.initialized", "round.started"})


def joined(events: Iterator[dict[str, JsonValue]]) -> Iterator[dict[str, JsonValue]]:
    """Yield world events with their `effects.part` events joined into them.

    An event that names `parts` holds the first effects; that many part
    events follow it at once and hold the rest. The joined event keeps the
    first event's sequence and lists every effect in order.
    """
    held: dict[str, JsonValue] | None = None
    effects: list[JsonValue] = []
    remaining = 0
    for event in events:
        payload = evidence_object(event["payload"])
        if event["kind"] == EFFECT_PART_KIND:
            check_evidence_fields(payload, {"effects"})
            part = evidence_array(payload["effects"])
            if held is None or not part:
                raise InvalidEvidence("An effects part has no open event.")
            effects.extend(part)
            remaining -= 1
            if remaining == 0:
                yield held
                held = None
            continue
        if held is not None:
            raise InvalidEvidence("An event ends before its effects parts.")
        if "parts" not in payload:
            yield event
            continue
        count = payload.pop("parts")
        if event["kind"] not in _PARTED_KINDS or type(count) is not int or count < 1:
            raise InvalidEvidence("An event names invalid effects parts.")
        effects = evidence_array(payload["effects"])
        held, remaining = event, count
    if held is not None:
        raise InvalidEvidence("The log ends inside an event's effects parts.")


def _world_reading(source: WorldSource) -> LogReading:
    return LogReading(
        source,
        WORLD_FORMAT,
        WORLD_FORMAT_VERSION,
        {"execution_id", "format", "frontier", "version"},
    )


type _Verified = tuple[VerificationResult, dict[str, JsonValue], LogReading]
type Observer = Callable[[ReplayItem], None]


def _verify(
    source: WorldSource, listener: ReplayListener | None
) -> Generator[ReplayItem, None, _Verified]:
    reading = _world_reading(source)
    events = joined(reading.events())
    first = next(events, None)
    if first is None:
        raise InvalidEvidence("World log contains no events.")
    replay = verify_events(
        itertools.chain((first,), events), reading.frontier, listener
    )
    while True:
        try:
            item = next(replay)
        except StopIteration as stop:
            result, state = stop.value
            break
        yield item
    if evidence_text(reading.header["execution_id"]) != result.execution_id:
        raise InvalidEvidence("World log header names another execution.")
    return result, state, reading


def _declared(events: Iterator[dict[str, JsonValue]]) -> ExecutionSpec:
    """Return the spec from the creation event and any schedule parts."""
    reader = DeclarationReader()
    for event in events:
        payload = evidence_object(event["payload"])
        if event["kind"] == "execution.created":
            reader.created(payload)
        else:
            reader.part(payload)
        if reader.spec is not None:
            return reader.spec
    raise InvalidEvidence("World log ends inside its declaration.")


@dataclass(frozen=True, slots=True, init=False)
class VerifiedWorld:
    """Bind verified reader values to the exact bytes of one world log.

    Later reads yield only events whose bytes match the verified log: the file
    identity, hash chain, and recorded hashes must agree before any event is
    released.
    """

    source: WorldSource = field(repr=False)
    file_digest: str
    world_digest: str
    frontier: int
    verification: VerificationResult
    _snapshot: LogSnapshot = field(repr=False)
    _execution: ExecutionSpec = field(repr=False)
    _state: dict[str, JsonValue] = field(repr=False)

    def __init__(
        self,
        source: WorldSource,
        observe: Observer | None = None,
        listener: ReplayListener | None = None,
    ) -> None:
        verifier = _verify(source, listener)
        while True:
            try:
                item = next(verifier)
            except StopIteration as stop:
                result, state, reading = stop.value
                break
            if observe is not None:
                observe(item)
        snapshot = reading.snapshot()
        object.__setattr__(self, "source", source)
        object.__setattr__(self, "file_digest", reading.file_digest)
        object.__setattr__(self, "world_digest", snapshot.marks[-1][1])
        object.__setattr__(self, "frontier", result.frontier)
        object.__setattr__(self, "verification", result)
        object.__setattr__(self, "_snapshot", snapshot)
        object.__setattr__(self, "_execution", _declared(self.events()))
        object.__setattr__(self, "_state", state)

    def moved(self, path: Path) -> "VerifiedWorld":
        """Return this verification bound to a byte-identical copy at `path`.

        The copy's digest must equal the verified log's digest, so the
        replay need not run again. Raise `InvalidEvidence` otherwise.
        """
        identity = copied_identity(path, self.file_digest)
        moved = object.__new__(VerifiedWorld)
        for name in VerifiedWorld.__slots__:
            object.__setattr__(moved, name, getattr(self, name))
        object.__setattr__(moved, "source", path)
        object.__setattr__(
            moved, "_snapshot", replace(self._snapshot, identity=identity)
        )
        return moved

    @property
    def execution_id(self) -> ExecutionId:
        """Return the verified execution identity."""
        return ExecutionId(UUID(self.verification.execution_id))

    @property
    def execution(self) -> ExecutionSpec:
        """Return the verified execution specification."""
        return self._execution.model_copy(deep=True)

    @property
    def state(self) -> dict[str, JsonValue]:
        """Return a detached copy of the verified frozen state."""
        encoded = canonical_bytes(self._state)
        return evidence_object(parse_json(encoded, max_bytes=len(encoded)))

    def write_to(self, destination: BinaryIO) -> None:
        """Copy only bytes bound to this verified log snapshot."""
        write_verified(self.source, self.file_digest, destination)

    def events(self) -> Iterator[dict[str, JsonValue]]:
        """Yield detached events whose bytes match the verified log.

        Effects parts are joined into the event that they continue.
        """
        return joined(checked_events(self.source, self._snapshot))

    def replay(self) -> Iterator[ReplayItem]:
        """Replay the verified bytes and yield each event with derived content.

        Delivery events carry references. The second item holds the exact
        delivered view content for `observation.delivered` events and None
        otherwise.
        """
        yield from verify_events(self.events(), self.frontier)


def verify_world(
    source: WorldSource, *, observe: Observer | None = None
) -> VerifiedWorld:
    """Verify a world log from a file path or bytes.

    The verifier re-runs the world rules on every logged action and checks
    independent invariants. Custom action code is not executed: the verifier
    checks its authority, versions, declared reads, and size rules, and takes
    its value or refusal from the log. Digests establish internal consistency
    under the local trusted-user model.

    `observe` receives each event with its derived view content during this
    one replay, so a reader that needs the content does not replay again. The
    log is not verified until this function returns: an observer must not
    publish what it derives before then.
    """
    try:
        return VerifiedWorld(source, observe)
    except OSError as exc:
        raise InvalidEvidence("World log is unreadable.") from exc


def write_verified(source: WorldSource, digest: str, destination: BinaryIO) -> None:
    """Copy the bytes of a verified log and check them against its digest.

    Raise `InvalidEvidence` when the bytes changed after verification; the
    caller discards the partial copy.
    """
    hasher = hashlib.sha256()
    if isinstance(source, bytes):
        hasher.update(source)
        destination.write(source)
    else:
        with source.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                hasher.update(chunk)
                destination.write(chunk)
    if hasher.hexdigest() != digest:
        raise InvalidEvidence("Evidence log changed after verification.")
