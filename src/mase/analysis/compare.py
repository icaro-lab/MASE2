"""Compare the designs of runs from their retained run manifests.

The comparison reads each `run.json` as JSON, without the schema of this
build, so it also reads runs of other builds. It does not verify evidence:
use `verify-run` with the build that made a run for that.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast

from mase.encoding import JsonValue, canonical_bytes, parse_json
from mase.run_manifest import design_fields

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

# Allow for differences in manifest size across file formats.
MAX_COMPARED_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_COMPARED_RUNS = 1_000
# Fields that name an entry in a list of declarations.
_KEYS = (
    "name",
    "record_id",
    "channel_id",
    "document_id",
    "factory_id",
    "scope_id",
    "group_id",
)
# Values that are compared whole: a provider catalog entry has many fields that
# change with the catalog, and its digest is compared separately.
_WHOLE = frozenset({"catalog_record"})
# Sections of the run manifest, most important first; others follow by name.
_ORDER = ("spec", "settings", "platform", "project", "sources", "agents", "scorer")
_DIGITS = re.compile(r"\d+")
_WIDTH = 72


@dataclass(frozen=True, slots=True)
class DesignValue:
    """Give one value of a design field and the runs that have it.

    `present` is false when the runs do not have the field. When the field
    groups several entries, such as one record field for many records,
    `distinct` counts the different values among those entries in each of
    these runs; `value` is then the one value only when `distinct` is 1.
    """

    value: JsonValue
    present: bool
    distinct: int
    runs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DesignDifference:
    """Describe one design field whose value differs between the runs.

    `path` names the field in the run manifest. A list entry appears by its
    name in brackets. A `#` in a name stands for a number, so one path can
    group the same field of many entries; `entries` counts them.
    """

    path: str
    entries: int
    values: tuple[DesignValue, ...]


@dataclass(frozen=True, slots=True)
class DesignComparison:
    """Hold the runs that were compared and the design fields that differ."""

    runs: tuple[tuple[str, Path], ...]
    differences: tuple[DesignDifference, ...]

    def to_json(self) -> dict[str, JsonValue]:
        """Return the comparison as JSON values."""
        return {
            "runs": [{"label": label, "path": str(path)} for label, path in self.runs],
            "differences": [
                {
                    "path": item.path,
                    "entries": item.entries,
                    "values": [
                        {
                            "value": value.value,
                            "present": value.present,
                            "distinct": value.distinct,
                            "runs": list(value.runs),
                        }
                        for value in item.values
                    ],
                }
                for item in self.differences
            ],
        }

    def to_text(self) -> str:
        """Return the comparison as text for people."""
        lines = ["Runs:"]
        lines += [f"  {label}  {path}" for label, path in self.runs]
        count = len(self.differences)
        lines += [
            "",
            f"{count} design {'field differs' if count == 1 else 'fields differ'}. "
            "The run "
            "identity, creation time, study placement, output options, project "
            "Git commit, request limits, and policy digests of model and controlled participants "
            "are not compared.",
        ]
        for item in self.differences:
            entries = f" ({item.entries} entries)" if item.entries > 1 else ""
            lines += ["", f"{item.path}{entries}"]
            for value in item.values:
                lines.append(f"  {_runs(value.runs)}: {_shown(value)}")
            lines += _first_change(item.values)
        return "\n".join(lines) + "\n"


def compare_runs(directories: Sequence[Path]) -> DesignComparison:
    """Compare the designs of runs. A study folder adds each of its runs.

    Raise `ValueError` when fewer than two runs remain or a manifest cannot
    be read.
    """
    found: list[Path] = []
    for directory in directories:
        found += _runs_in(Path(directory))
    if len(found) < 2:
        raise ValueError("Compare needs at least two runs")
    if len(found) > MAX_COMPARED_RUNS:
        raise ValueError(f"Compare reads at most {MAX_COMPARED_RUNS} runs")
    labels = _labels(len(found))
    empty: set[_Path] = set()
    fields = [dict(_leaves(_normal(_manifest(path)), empty)) for path in found]
    paths = {path for item in fields for path in item}
    groups: dict[str, list[_Path]] = {}
    for path in sorted(paths):
        values = {
            canonical_bytes(item[path]) if path in item else b"" for item in fields
        }
        # For a nonempty object its children already show the difference.
        if len(values) > 1 and (values != {b"{}", b""} or path in empty):
            groups.setdefault(_display(path), []).append(path)
    differences = tuple(
        _difference(template, members, fields, labels)
        for template, members in sorted(groups.items(), key=lambda item: _rank(item[0]))
    )
    return DesignComparison(tuple(zip(labels, found, strict=True)), differences)


def _runs_in(directory: Path) -> list[Path]:
    """Return the run folder, or the run folders of a study folder, in order."""
    if (directory / "run.json").is_file():
        return [directory]
    if (directory / "study.json").is_file():
        # Study runs sit at runs/<condition>/<replicate>/a<attempt>, or at
        # runs/<condition>/<replicate> in study format 1. Other files named
        # run.json inside a run folder are not runs.
        runs = sorted(
            path.parent
            for pattern in ("runs/*/*/run.json", "runs/*/*/a*/run.json")
            for path in directory.glob(pattern)
            if not path.is_symlink()
        )
        if runs:
            return runs
    raise ValueError(f"{directory} has no run.json and no study runs")


def _manifest(directory: Path) -> dict[str, JsonValue]:
    path = directory / "run.json"
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("A run manifest must be a regular file")
        raw = stream.read(MAX_COMPARED_MANIFEST_BYTES + 1)
    if len(raw) > MAX_COMPARED_MANIFEST_BYTES:
        raise ValueError("A run manifest exceeds the compare read limit")
    value = parse_json(raw, max_bytes=MAX_COMPARED_MANIFEST_BYTES)
    if not isinstance(value, dict) or not isinstance(value.get("spec"), dict):
        raise ValueError(f"{path} is not a run manifest")
    return value


def _normal(manifest: dict[str, JsonValue]) -> JsonValue:
    """Remove run identity and name each run-bound ID by what it identifies."""
    value = design_fields(manifest)
    sources = value.get("sources")
    if isinstance(sources, dict):
        sources.pop("scope", None)
    spec = cast("dict[str, JsonValue]", value["spec"])
    participants = spec.get("participants")
    names: dict[str, str] = {}
    execution = spec.get("execution_id")
    if isinstance(execution, str):
        names[execution] = "<execution>"
    for item in participants if isinstance(participants, list) else []:
        if isinstance(item, dict):
            identity, name = item.get("participant_id"), item.get("name")
            if isinstance(identity, str) and isinstance(name, str):
                names[identity] = f"@{name}"
    text = canonical_bytes(value).decode()
    for identity, name in names.items():
        text = text.replace(f'"{identity}"', json.dumps(name))
    return parse_json(text, max_bytes=len(text.encode()) + 1)


# Each segment identifies a dictionary key or a named entry in a list.
type _Path = tuple[tuple[str, bool], ...]


def _leaves(
    value: JsonValue, empty: set[_Path], path: _Path = ()
) -> Iterator[tuple[_Path, JsonValue]]:
    """Compare keys literally and keep empty objects distinct from missing keys."""
    if isinstance(value, dict):
        if not value:
            empty.add(path)
        yield path, {}
        for key, item in value.items():
            field = (*path, (key, False))
            if key in _WHOLE:
                yield field, item
            else:
                yield from _leaves(item, empty, field)
        return
    if isinstance(value, list) and value:
        names = [_entry_name(item) for item in value]
        if None not in names and len(set(names)) == len(names):
            for name, item in zip(names, value, strict=True):
                assert name is not None
                yield from _leaves(item, empty, (*path, (name, True)))
            return
    yield path, value


def _display(path: _Path) -> str:
    segments: list[str] = []
    for name, entry in path:
        if entry:
            label = _DIGITS.sub("#", name)
            segments.append("[" + label.replace("\\", "\\\\").replace("]", "\\]") + "]")
        elif re.fullmatch(r"[\w-]+", name):
            segments.append(("." if segments else "") + name)
        else:
            segments.append("[" + json.dumps(name, ensure_ascii=False) + "]")
    return "".join(segments)


def _entry_name(item: JsonValue) -> str | None:
    if not isinstance(item, dict):
        return None
    for key in _KEYS:
        name = item.get(key)
        if isinstance(name, str):
            return name
    # An agent definition names its participant through its budget.
    definition = item.get("definition")
    if isinstance(definition, dict):
        account = definition.get("account")
        budget = account.get("budget") if isinstance(account, dict) else None
        owner = budget.get("participant_id") if isinstance(budget, dict) else None
        if isinstance(owner, str):
            return owner
    return None


def _rank(path: str) -> tuple[int, str]:
    section = re.split(r"[.\[]", path, maxsplit=1)[0]
    rank = _ORDER.index(section) if section in _ORDER else len(_ORDER)
    return rank, path


def _difference(
    template: str,
    members: list[_Path],
    fields: list[dict[_Path, JsonValue]],
    labels: list[str],
) -> DesignDifference:
    # Runs share a line only when each entry has the same value in them.
    by_value: dict[bytes, tuple[DesignValue, list[str]]] = {}
    for label, item in zip(labels, fields, strict=True):
        entries = {str(i): item[path] for i, path in enumerate(members) if path in item}
        distinct = {canonical_bytes(value) for value in entries.values()}
        value: JsonValue = next(iter(entries.values())) if len(distinct) == 1 else None
        shown = DesignValue(value, bool(entries), len(distinct), ())
        by_value.setdefault(canonical_bytes(entries), (shown, []))[1].append(label)
    values = tuple(
        DesignValue(shown.value, shown.present, shown.distinct, tuple(runs))
        for shown, runs in by_value.values()
    )
    return DesignDifference(template, len(members), values)


def _first_change(values: tuple[DesignValue, ...]) -> list[str]:
    """Show where two long texts first differ."""
    texts = [item.value for item in values if item.present and item.distinct == 1]
    if len(values) != 2 or len(texts) != 2:
        return []
    left, right = texts
    if not isinstance(left, str) or not isinstance(right, str):
        return []
    if max(len(left), len(right)) <= _WIDTH:
        return []
    start = next(
        (
            index
            for index, (one, two) in enumerate(zip(left, right, strict=False))
            if one != two
        ),
        min(len(left), len(right)),
    )
    begin = max(0, start - 20)
    shown = (
        (values[0].runs[0], left[begin : start + 40]),
        (values[1].runs[0], right[begin : start + 40]),
    )
    return [
        f"  first difference at character {start:,}:",
        *(
            f"    {label}: ...{json.dumps(text, ensure_ascii=False)}"
            for label, text in shown
        ),
    ]


def _labels(count: int) -> list[str]:
    if count <= 26:
        return [chr(ord("A") + index) for index in range(count)]
    return [f"R{index + 1}" for index in range(count)]


def _runs(labels: tuple[str, ...]) -> str:
    if len(labels) <= 8:
        return ", ".join(labels)
    return f"{', '.join(labels[:6])}, ... ({len(labels)} runs)"


def _shown(value: DesignValue) -> str:
    if not value.present:
        return "absent"
    if value.distinct != 1:
        return f"{value.distinct} different values among the entries"
    text = json.dumps(value.value, ensure_ascii=False)
    if len(text) <= _WIDTH:
        return text
    digest = hashlib.sha256(canonical_bytes(value.value)).hexdigest()[:12]
    if isinstance(value.value, str):
        return (
            f'{json.dumps(value.value[:48], ensure_ascii=False)[:-1]}..." '
            f"({len(value.value):,} characters, sha256 {digest})"
        )
    if isinstance(value.value, list):
        return f"list of {len(value.value):,} items, sha256 {digest}"
    return f"{text[:48]}... (sha256 {digest})"
