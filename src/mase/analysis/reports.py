"""Write readable transcripts and document diffs from verified inputs."""

import hashlib
import json
import os
import re
import stat
import tempfile
from collections import OrderedDict, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Protocol
from urllib.parse import quote

from mase.analysis.diffs import document_diff
from mase.declaration import DeclarationReader
from mase.encoding import JsonValue, canonical_bytes, parse_json
from mase.evidence import VerifiedWorld
from mase.evidence_types import (
    evidence_array,
    evidence_integer,
    evidence_model,
    evidence_object,
    evidence_text,
)
from mase.run_artifacts import private_digest, replace_file
from mase.run_settings import DEFAULT_TRANSCRIPTS
from mase.schemas import DeliveredView, ExecutionSpec, ParticipantMode, ViewRecord
from mase.verify.accounting import VerifiedAccounting
from mase.verify.world import ReplayItem
from mase.view.model import View
from mase.view.render import render_current
from mase.world.effects import DocumentChanged


def _private_directory(path: Path, *, parents: bool) -> None:
    try:
        path.mkdir(mode=0o700, parents=parents, exist_ok=True)
        info = path.lstat()
    except OSError:
        raise ValueError("Analysis output directory is unavailable") from None
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("Analysis output directory must be a private directory")


def output_name(name: str, identity: str, used: set[str]) -> str:
    """Make a safe file name from a participant name and limit its length."""
    encoded = quote(name, safe="-_ ")
    if encoded in {".", "..", ""}:
        encoded = "item"
    if len(encoded) > 200:
        encoded = (
            quote(name[:12], safe="-_ ")
            + "-"
            + hashlib.sha256(identity.encode()).hexdigest()[:12]
        )
    if encoded.casefold() in used:
        encoded += "-" + hashlib.sha256(identity.encode()).hexdigest()[:12]
    used.add(encoded.casefold())
    return encoded


def fenced(text: str, language: str = "") -> str:
    """Keep retained text inside a fence longer than any fence in that text."""
    marker = "`" * max(
        3, 1 + max((len(item) for item in re.findall(r"`+", text)), default=0)
    )
    return f"{marker}{language}\n{text}\n{marker}\n"


DIFF_FOLDER = "tables/diffs"
TRANSCRIPT_FOLDER = "transcripts"
REPORT_FOLDERS = (DIFF_FOLDER, TRANSCRIPT_FOLDER)
# Transcript files that the writer keeps open at one time.
_OPEN_FILES = 32


class _Sink(Protocol):
    def write(self, relative: str, data: bytes) -> None: ...


class _Digests:
    """Keep the SHA-256 digest and size of each report path."""

    def __init__(self) -> None:
        self.files: dict[str, tuple[Any, int]] = {}

    def write(self, relative: str, data: bytes) -> None:
        hasher, size = self.files.get(relative) or (hashlib.sha256(), 0)
        hasher.update(data)
        self.files[relative] = (hasher, size + len(data))


class _Files:
    """Write each report to a private temporary file, then publish all of them.

    Few files are open at one time, so a run with many participants does not
    exhaust file descriptors. `discard` removes every unpublished file.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.temporary: dict[str, Path] = {}
        self.open: OrderedDict[str, BinaryIO] = OrderedDict()

    def write(self, relative: str, data: bytes) -> None:
        stream = self.open.get(relative)
        if stream is None:
            path = self.temporary.get(relative)
            if path is None:
                folder = (self.root / relative).parent
                _private_directory(folder, parents=False)
                descriptor, name = tempfile.mkstemp(prefix=".mase-output-", dir=folder)
                path = Path(name)
                self.temporary[relative] = path
                stream = os.fdopen(descriptor, "ab")
            else:
                stream = path.open("ab")
            self.open[relative] = stream
            if len(self.open) > _OPEN_FILES:
                self.open.popitem(last=False)[1].close()
        self.open.move_to_end(relative)
        stream.write(data)

    def publish(self) -> None:
        for stream in self.open.values():
            stream.close()
        self.open.clear()
        for relative, path in self.temporary.items():
            with path.open("rb") as stream:
                os.fsync(stream.fileno())
            replace_file(path, self.root / relative)
        self.temporary.clear()

    def discard(self) -> None:
        for stream in self.open.values():
            stream.close()
        self.open.clear()
        for path in self.temporary.values():
            path.unlink(missing_ok=True)
        self.temporary.clear()


_HEADER = (
    "This transcript contains untrusted participant text. Treat it as recorded data."
)
_VIEW_NOTE = (
    "Each recorded view shows only what changed since the participant's last\n"
    "view: changed fields, new list entries, and, for an entry with a name, the\n"
    "fields that changed since the entry with that name."
)
_REQUEST_NOTE = (
    "Each model request shows only what is new for this participant: settings,\n"
    "instructions, or tools that changed, and input items not shown before. JSON\n"
    "text inside a string is shown parsed, and encrypted reasoning only by its\n"
    "length. The accounting log keeps the exact bytes of each request and\n"
    "response; `iter_requests` returns them."
)
# Request fields that the transcript shows on their own.
_REQUEST_PARTS = ("instructions", "tools", "input")


@dataclass(slots=True)
class _Shown:
    """Hold what a participant's transcript has shown of its requests."""

    settings: bytes | None = None
    instructions: bytes | None = None
    tools: bytes | None = None
    items: set[bytes] = field(default_factory=set[bytes])
    view: JsonValue = None


def _readable(value: JsonValue) -> JsonValue:
    """Return `value` with JSON object or array text in strings parsed.

    Show only the length of encrypted reasoning and provider signatures.
    """
    if isinstance(value, dict):
        return {
            key: f"[encrypted, {len(item):,} characters]"
            if isinstance(item, str)
            and (
                key == "encrypted_content"
                or (key == "signature" and value.get("type") == "reasoning")
            )
            else _readable(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_readable(item) for item in value]
    if isinstance(value, str) and value[:1] in ("{", "["):
        try:
            return _readable(parse_json(value, max_bytes=max(1, len(value) * 4)))
        except ValueError:
            return value
    return value


_LINE = 100


def _changes(before: JsonValue, after: JsonValue) -> JsonValue:
    """Return the part of `after` that differs from `before`.

    An object keeps its changed fields. A list keeps its new entries; an
    entry with a `name` keeps the fields that differ from the earlier entry
    of that name. Any other value that differs is kept whole.
    """
    if isinstance(before, dict) and isinstance(after, dict):
        return {
            key: _changes(before.get(key), item)
            for key, item in after.items()
            if key not in before
            or canonical_bytes(before[key]) != canonical_bytes(item)
        }
    if isinstance(before, list) and isinstance(after, list):
        earlier = {canonical_bytes(item) for item in before}
        named = {
            item["name"]: item
            for item in before
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        }
        entries: list[JsonValue] = []
        for item in after:
            if canonical_bytes(item) in earlier:
                continue
            name = item.get("name") if isinstance(item, dict) else None
            if isinstance(name, str) and name in named:
                change = _changes(named[name], item)
                entries.append(
                    {"name": name, **change} if isinstance(change, dict) else change
                )
            else:
                entries.append(item)
        return entries
    return after


def _layout(value: JsonValue, indent: int = 0) -> str:
    """Return JSON with each value on one line when it has at most `_LINE` characters."""
    flat = json.dumps(value, ensure_ascii=False, separators=(", ", ": "))
    if len(flat) <= _LINE or not isinstance(value, (dict, list)) or not value:
        return flat
    inner = " " * (indent + 2)
    if isinstance(value, dict):
        lines = [
            f"{inner}{json.dumps(key, ensure_ascii=False)}: "
            + _layout(item, indent + 2).lstrip()
            for key, item in value.items()
        ]
        opening, closing = "{", "}"
    else:
        lines = [inner + _layout(item, indent + 2).lstrip() for item in value]
        opening, closing = "[", "]"
    return opening + "\n" + ",\n".join(lines) + "\n" + " " * indent + closing


def _pretty(value: JsonValue) -> str:
    return fenced(_layout(_readable(value)), "json")


# These participants send provider requests; the accounting log holds them.
_PROVIDER_MODES = {ParticipantMode.LIVE, ParticipantMode.CONTROLLED}


class _Reports:
    """Build document diffs and transcripts from verified logs in two passes.

    A participant that sends provider requests has a transcript of its exact
    requests and responses; that needs the accounting log, not a replay. Any
    other participant's transcript shows the views it received, and only a
    replay of the world rules derives them. `observe` takes the items of the
    replay that verifies the world log, so no second replay runs. `finish`
    reads the checked events and the accounting log. Each transcript file is
    written by one of the two passes, in event order.

    The output is a pure function of the verified logs, so a reader can
    rebuild it and compare it with the retained files.
    """

    def __init__(self, sink: _Sink, *, transcripts: bool) -> None:
        self.sink = sink
        self.transcripts = transcripts
        self.declaration = DeclarationReader()
        self.spec: ExecutionSpec | None = None
        self.names: dict[str, str] = {}
        self.providers: set[str] = set()
        self.shown: dict[str, _Shown] = defaultdict(_Shown)

    def _start(self, spec: ExecutionSpec) -> None:
        self.spec = spec
        used: set[str] = set()
        for item in spec.participants:
            identity = str(item.participant_id)
            self.names[identity] = (
                f"{TRANSCRIPT_FOLDER}/{output_name(item.name, identity, used)}.md"
            )
            if item.mode in _PROVIDER_MODES:
                self.providers.add(identity)
        for item in spec.participants:
            identity = str(item.participant_id)
            note = _REQUEST_NOTE if identity in self.providers else _VIEW_NOTE
            self._say(identity, f"# {item.name}\n\n{_HEADER}\n\n{note}\n")

    def _say(self, participant: str, text: str) -> None:
        if self.transcripts:
            self.sink.write(self.names[participant], text.encode())

    def _decision(self, event: dict[str, JsonValue]) -> None:
        payload = evidence_object(event["payload"])
        self._say(
            evidence_text(payload["participant_id"]),
            "\nRecorded decision:\n" + _pretty(payload),
        )

    def observe(self, item: ReplayItem) -> None:
        """Write the transcripts of participants without provider requests."""
        event, content = item
        if self.spec is None:
            payload = evidence_object(event["payload"])
            if event["kind"] == "execution.created":
                self.declaration.created(payload)
            else:
                self.declaration.part(payload)
            if self.declaration.spec is not None:
                self._start(self.declaration.spec)
            return
        if not self.transcripts:
            return
        kind = event["kind"]
        if kind == "observation.delivered":
            record = evidence_model(ViewRecord, evidence_object(event["payload"]))
            participant = str(record.participant_id)
            if participant in self.providers:
                return
            if content is None:
                raise ValueError("A verified delivered view has no retained content")
            delivered = DeliveredView(
                execution_id=record.execution_id,
                participant_id=record.participant_id,
                view_id=record.view_id,
                round=record.round,
                cut_sequence=record.cut_sequence,
                access_version=record.access_version,
                content=content,
            )
            self._say(
                participant,
                f"\n## Round {record.round}\n"
                + self._view(
                    participant, render_current(View.build(self.spec, delivered))
                ),
            )
        elif _is_decision(event) and _subject(event) not in self.providers:
            self._decision(event)

    def finish(
        self, world: VerifiedWorld, accounting: VerifiedAccounting | None
    ) -> None:
        """Write provider participants' transcripts and the document diffs."""
        if self.spec is None:
            raise ValueError("The replay pass did not see the declaration")
        requests: dict[tuple[str, int], list[tuple[int, int, str, str | None]]] = (
            defaultdict(list)
        )
        if self.transcripts and accounting is not None:
            for record in accounting.iter_records():
                requests[str(record.participant_id), record.round].append(
                    (
                        record.step,
                        record.attempt,
                        record.request_digest,
                        record.response_digest,
                    )
                )
        participants = {
            str(item.participant_id): item.name for item in self.spec.participants
        }
        resources: dict[str, str] = {}
        documents: dict[str, str] = {}
        folders: dict[str, str] = {}
        used: set[str] = set()
        for event in world.events():
            payload = evidence_object(event["payload"])
            if self.transcripts and event["kind"] == "observation.delivered":
                participant = evidence_text(payload["participant_id"])
                if participant in self.providers:
                    self._requests(
                        participant,
                        evidence_integer(payload["round"]),
                        requests,
                        accounting,
                    )
            elif (
                self.transcripts
                and _is_decision(event)
                and _subject(event) in self.providers
            ):
                self._decision(event)
            for raw in evidence_array(payload.get("effects", [])):
                effect = evidence_object(raw)
                identity = effect.get("resource_id")
                if effect["kind"] == "resource.created":
                    identity = evidence_text(identity)
                    namespace = effect.get("namespace")
                    prefix = (
                        "" if namespace is None else participants[str(namespace)] + "/"
                    )
                    resources[identity] = prefix + evidence_text(effect["name"])
                elif effect["kind"] == "document.changed":
                    identity = evidence_text(identity)
                    text = evidence_model(DocumentChanged, effect).applied(
                        documents.get(identity, "")
                    )
                    version = evidence_integer(effect["version"])
                    if identity not in folders:
                        folders[identity] = output_name(
                            resources[identity], identity, used
                        )
                    self.sink.write(
                        f"{DIFF_FOLDER}/{folders[identity]}/{version}.diff",
                        document_diff(
                            documents.get(identity, ""),
                            text,
                            resources[identity],
                            version,
                        ).encode(),
                    )
                    documents[identity] = text

    def _requests(
        self,
        participant: str,
        round_number: int,
        requests: dict[tuple[str, int], list[tuple[int, int, str, str | None]]],
        accounting: VerifiedAccounting | None,
    ) -> None:
        self._say(participant, f"\n## Round {round_number}\n")
        calls = sorted(requests.pop((participant, round_number), []))
        if not calls:
            self._say(participant, "\nNo request was sent for this view.\n")
            return
        assert accounting is not None
        for step, attempt, request, response in calls:
            self._say(
                participant,
                f"\n### Step {step}, attempt {attempt}\n"
                + self._request(participant, request, accounting.body(request)),
            )
            if response is not None:
                self._say(
                    participant,
                    self._response(participant, response, accounting.body(response)),
                )

    def _request(self, participant: str, digest: str, body: bytes) -> str:
        """Return the text of one request: what is new since earlier ones."""
        lines = [f"\nRequest {digest[:12]}, {len(body):,} bytes.\n"]
        try:
            value = parse_json(body, max_bytes=max(1, len(body)))
        except ValueError:
            value = None
        if not isinstance(value, dict):
            return "".join(
                [*lines, "\nRequest text:\n", fenced(body.decode("utf-8", "replace"))]
            )
        shown = self.shown[participant]
        settings = {
            key: item for key, item in value.items() if key not in _REQUEST_PARTS
        }
        encoded = canonical_bytes(settings)
        if encoded != shown.settings:
            shown.settings = encoded
            lines += ["\nSettings:\n", _pretty(settings)]
        instructions = value.get("instructions")
        if instructions is not None:
            encoded = canonical_bytes(instructions)
            if encoded != shown.instructions:
                shown.instructions = encoded
                text = (
                    instructions
                    if isinstance(instructions, str)
                    else json.dumps(instructions, ensure_ascii=False, indent=2)
                )
                lines += ["\nInstructions:\n", fenced(text)]
        tools = value.get("tools")
        encoded = canonical_bytes(tools)
        if encoded != shown.tools:
            shown.tools = encoded
            lines += (
                ["\nNo tools are offered.\n"]
                if tools is None
                else ["\nTools:\n", _pretty(tools)]
            )
        items = value.get("input")
        if isinstance(items, list):
            new: list[JsonValue] = []
            for item in items:
                encoded = hashlib.sha256(canonical_bytes(item)).digest()
                if encoded not in shown.items:
                    shown.items.add(encoded)
                    new.append(item)
            earlier = len(items) - len(new)
            lines.append(
                f"\nInput: {_count(len(items), 'item')}, {earlier} shown before."
                + (" New items:\n" if new else "\n")
            )
            lines += [_pretty(item) for item in new]
        return "".join(lines)

    def _view(self, participant: str, text: str) -> str:
        """Return what a scripted participant's view changes in its last view."""
        value = parse_json(text, max_bytes=max(1, len(text) * 4))
        shown = self.shown[participant]
        change = _changes(shown.view, value)
        shown.view = value
        if isinstance(change, dict) and isinstance(value, dict) and "round" in value:
            change = {"round": value["round"], **change}
        return "\nRecorded view for the scripted participant, changes:\n" + _pretty(
            change
        )

    def _response(self, participant: str, digest: str, body: bytes) -> str:
        """Return the output items of a response, or its text if it has none.

        The decision log identifies the accepted calls. A later request that
        repeats an output item does not show it again.
        """
        lines = [f"\nResponse {digest[:12]}, {len(body):,} bytes."]
        try:
            value = parse_json(body, max_bytes=max(1, len(body)))
        except ValueError:
            value = None
        items = value.get("output") if isinstance(value, dict) else None
        if not isinstance(items, list):
            lines += [
                " Response text (invalid UTF-8 bytes are replaced):\n",
                fenced(body.decode("utf-8", errors="replace"), "json"),
            ]
            return "".join(lines)
        shown = self.shown[participant]
        lines.append(f" Output: {_count(len(items), 'item')}.\n")
        for item in items:
            shown.items.add(hashlib.sha256(canonical_bytes(item)).digest())
            lines.append(_pretty(item))
        return "".join(lines)


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _is_decision(event: dict[str, JsonValue]) -> bool:
    kind = str(event["kind"])
    return kind.startswith("decision.") and kind != "decision.started"


def _subject(event: dict[str, JsonValue]) -> str:
    return evidence_text(evidence_object(event["payload"])["participant_id"])


class ReportWriter:
    """Write document diffs and, if selected, protected participant transcripts.

    Pass `observe` to the world verification, then call `publish` with the
    verified logs. Each file is written in full before any file replaces a
    retained one; `discard` removes unpublished files after a failure.
    """

    def __init__(self, root: Path, *, transcripts: bool = DEFAULT_TRANSCRIPTS) -> None:
        # Folders that this writer creates; `discard` removes them if empty.
        self._created: list[Path] = []
        for folder in REPORT_FOLDERS if transcripts else (DIFF_FOLDER,):
            path = root / folder
            missing = [item for item in (path, *path.parents) if not item.exists()]
            # Create each missing folder privately, the outermost first.
            for item in reversed(missing):
                _private_directory(item, parents=False)
            self._created += missing
        self._files = _Files(root)
        self._reports = _Reports(self._files, transcripts=transcripts)
        self.observe = self._reports.observe

    def publish(
        self, world: VerifiedWorld, accounting: VerifiedAccounting | None
    ) -> None:
        self._reports.finish(world, accounting)
        self._files.publish()
        self._created.clear()

    def discard(self) -> None:
        self._files.discard()
        for path in self._created:
            try:
                path.rmdir()
            except OSError:
                continue
        self._created.clear()


class ReportCheck:
    """Recreate document changes and transcripts and compare them with the saved files.

    Pass `observe` to the world verification, then call `matches`.
    """

    def __init__(self, *, transcripts: bool = DEFAULT_TRANSCRIPTS) -> None:
        self._expected = _Digests()
        self._reports = _Reports(self._expected, transcripts=transcripts)
        self.observe = self._reports.observe

    def matches(
        self, world: VerifiedWorld, accounting: VerifiedAccounting | None, root: Path
    ) -> bool:
        """Return whether the retained files equal the rebuild.

        An extra, missing, or changed file gives False. Without transcripts,
        the transcript folder must be absent or empty.
        """
        self._reports.finish(world, accounting)
        retained: set[str] = set()
        for folder in REPORT_FOLDERS:
            base = root / folder
            if not base.is_dir():
                continue
            for path in base.rglob("*"):
                if path.is_symlink() or (path.exists() and not path.is_dir()):
                    retained.add(path.relative_to(root).as_posix())
        expected = self._expected.files
        if retained != set(expected):
            return False
        for relative, (hasher, size) in expected.items():
            path = root / relative
            try:
                if path.lstat().st_size != size or private_digest(path) != (
                    hasher.hexdigest()
                ):
                    return False
            except (OSError, ValueError):
                return False
        return True


def write_reports(
    world: VerifiedWorld,
    accounting: VerifiedAccounting | None,
    root: Path,
    *,
    transcripts: bool = DEFAULT_TRANSCRIPTS,
) -> None:
    """Write the reports of verified logs that were verified without a writer.

    This replays the world log once more. A caller that verifies the log
    itself passes `ReportWriter.observe` to the verification instead.
    """
    writer = ReportWriter(root, transcripts=transcripts)
    try:
        for item in world.replay():
            writer.observe(item)
        writer.publish(world, accounting)
    finally:
        writer.discard()
