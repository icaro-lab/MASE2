"""Collect the content of the run viewer from a verified run.

The content is one JSON object. A static page embeds it; a local server can
return the same object, so both use one page.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import asdict
from typing import TYPE_CHECKING

from mase.analysis.exposure import iter_message_deliveries
from mase.analysis.io import read_tables
from mase.analysis.load import Verification, load
from mase.analysis.requests import RequestRecord, requests_of
from mase.analysis.rows import RunTables
from mase.encoding import JsonValue, parse_json
from mase.run_artifacts import read_private
from mase.run_costs import cost_breakdown, response_sources
from mase.run_layout import RunLayout, RunPath, run_directory
from mase.run_manifest import MAX_RUN_MANIFEST_BYTES
from mase.run_outcomes import MAX_STATUS_BYTES, RunStatus
from mase.run_provenance import checked_requests, verify_run
from mase.run_scores import read_score
from mase.scoring import MAX_SCORE_BYTES, ScoreReport
from mase.study.attempts import read_log

if TYPE_CHECKING:
    from mase.application import RunResult

VIEW_FORMAT = 1
# The page keeps every table row. Turn details (model input, calls, and
# replies) stop at this size; the page then names the transcripts instead.
DEFAULT_DETAIL_BYTES = 8 * 1024 * 1024


def view_data(
    run: RunPath | RunResult,
    *,
    verification: Verification = "full",
    detail_bytes: int = DEFAULT_DETAIL_BYTES,
) -> dict[str, JsonValue]:
    """Return the viewer content of one run as a JSON object.

    `verification` selects the check before the read, as in `load`. Turn
    details come from the exact requests and responses that the `"full"` or
    `"evidence"` check reads; they stop at `detail_bytes`.
    """
    directory = run_directory(run)
    if verification == "full":
        verified = verify_run(directory, check_reports=False)
        tables = verified.tables
        if tables is None:
            raise ValueError("The run has no analysis tables")
        checked = verified.accounting
        names = {
            str(p.participant_id): p.name for p in verified.world.execution.participants
        }
    elif verification == "evidence":
        checked, names = checked_requests(directory)
        tables = read_tables(RunLayout(directory).tables)
    else:
        tables = load(directory, verification=verification)
        checked, names = None, {}
    requests: Iterable[RequestRecord] = (
        () if checked is None else requests_of(checked, names, last_per_turn=True)
    )
    layout = RunLayout(directory)
    manifest = _recorded(layout)
    status = RunStatus.model_validate_json(
        read_private(layout.status, limit=MAX_STATUS_BYTES)
    )
    run_identity = _section(manifest, "run")
    report = _score(layout, run_identity)
    index = {
        row.participant_id: number for number, row in enumerate(tables.participants)
    }
    details: dict[str, JsonValue] = {}
    complete = verification != "files" and _details(
        requests, index, detail_bytes, details
    )
    sources = response_sources(manifest.get("agents"))
    costs = cost_breakdown(sources, status, tables.turns)
    received, repeated = _received(tables, index)
    project = _section(manifest, "project")
    return {
        "format": VIEW_FORMAT,
        "run": {
            "execution_id": run_identity.get("execution_id"),
            "project": project.get("id"),
            "project_version": project.get("version"),
            "study": run_identity.get("study"),
            "condition": run_identity.get("condition"),
            "replicate": run_identity.get("replicate"),
            "attempt": run_identity.get("attempt"),
            "seed": run_identity.get("seed"),
            "created_at": run_identity.get("created_at"),
            "mase_version": _section(manifest, "platform").get("version"),
            "rounds": _section(manifest, "spec").get("rounds"),
            "verification": verification,
            "transcripts": (directory / "transcripts").is_dir(),
        },
        "status": status.model_dump(mode="json"),
        "score": None if report is None else report.model_dump(mode="json"),
        "costs": asdict(costs),
        "participants": [
            {
                "name": row.name,
                "mode": row.mode,
                "model": row.model,
                "response_source": row.response_source
                or sources.get(row.participant_id),
                "groups": list(row.groups),
            }
            for row in tables.participants
        ],
        "activity": [
            [index[row.participant_id], row.started_round, row.ended_round]
            for row in tables.activity
        ],
        "turns": [
            [
                row.round,
                index[row.participant_id],
                row.status,
                row.ended,
                row.steps,
                row.reads,
                row.actions_accepted,
                row.actions_refused,
                row.input_tokens,
                row.output_tokens,
                row.cost_nanodollars,
                row.latency_ms,
                row.reply_text,
            ]
            for row in tables.turns
        ],
        "requests": _requests(tables, index),
        "actions": [
            [
                row.round,
                index[row.participant_id],
                row.position,
                row.action,
                row.target,
                row.outcome,
                row.reason,
                row.version_before,
                row.version_after,
                row.sequence,
                row.call_id,
            ]
            for row in tables.actions
        ],
        "messages": [
            [
                row.round,
                row.sequence,
                row.channel,
                index[row.sender_id],
                [index[item] for item in row.recipients if item in index],
                row.text,
            ]
            for row in tables.messages
        ],
        "received": received,
        "repeated": repeated,
        "records": [
            [
                row.record,
                row.version,
                row.round,
                row.author,
                row.action,
                row.sequence,
                row.value,
            ]
            for row in tables.records
        ],
        "documents": [
            [
                row.document,
                row.version,
                row.round,
                row.author,
                row.action,
                row.sequence,
                row.lines_added,
                row.lines_removed,
            ]
            for row in tables.documents
        ],
        "due": [
            [row.round, row.record, index[row.writer_id], row.status]
            for row in tables.due
        ],
        "interventions": [
            [
                row.round,
                row.sequence,
                row.kind,
                index.get(row.participant_id),
                row.resource_id,
                row.right,
                row.active,
            ]
            for row in tables.interventions
        ],
        "details": details,
        "details_complete": complete,
    }


def _score(layout: RunLayout, run: dict[str, JsonValue]) -> ScoreReport | None:
    """Use the study's selected scorer when the run belongs to its log."""
    folder = layout.root.resolve()
    if run.get("attempt") is not None and len(folder.parents) >= 4:
        root = folder.parents[3]
        if (root / "study.json").is_file():
            log = read_log(root)
            if log.scorer and any(
                str(c.execution_id) == run.get("execution_id")
                and root / c.path == folder
                for c in log.claims
            ):
                return read_score(layout.root, log.scorer)
    if not layout.score.is_file():
        return None
    return ScoreReport.model_validate_json(
        read_private(layout.score, limit=MAX_SCORE_BYTES)
    )


def embedded_json(value: JsonValue) -> str:
    """Escape the opening bracket of an HTML tag in embedded JSON."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).replace(
        "<", "\\u003c"
    )


def _recorded(layout: RunLayout) -> dict[str, JsonValue]:
    """Return `run.json` without its schema check.

    `load` has checked the file against the run's checksums. A run of another
    build can have another `run.json` format; the fields that the page shows
    keep their place in it.
    """
    value = parse_json(
        read_private(layout.inputs, limit=MAX_RUN_MANIFEST_BYTES),
        max_bytes=MAX_RUN_MANIFEST_BYTES,
    )
    if not isinstance(value, dict):
        raise ValueError("Run manifest is not a JSON object")
    return value


def _section(manifest: dict[str, JsonValue], name: str) -> dict[str, JsonValue]:
    value = manifest.get(name)
    return value if isinstance(value, dict) else {}


def _requests(tables: RunTables, index: dict[str, int]) -> list[JsonValue]:
    """Sum the requests of each turn: count, resends, and cache counts.

    Cache reads and writes each sum the input of the completed requests that
    report them: some providers report reads but no writes.
    """
    totals: dict[tuple[int, int], list[int]] = defaultdict(lambda: [0, 0, 0, 0, 0, 0])
    for row in tables.dispatches:
        if row.participant_id not in index:
            continue
        total = totals[(row.round, index[row.participant_id])]
        total[0] += 1
        total[1] += row.attempt > 0
        if row.state != "completed":
            continue
        if row.cache_read_tokens is not None:
            total[2] += row.input_tokens or 0
            total[3] += row.cache_read_tokens
        if row.cache_write_tokens is not None:
            total[4] += row.input_tokens or 0
            total[5] += row.cache_write_tokens
    return [[*key, *value] for key, value in sorted(totals.items())]


def _received(
    tables: RunTables, index: dict[str, int]
) -> tuple[list[JsonValue], list[JsonValue]]:
    """Distinguish a new delivery from a message that remains visible."""
    fresh: dict[tuple[int, int], list[JsonValue]] = defaultdict(list)
    repeated: dict[tuple[int, int], list[JsonValue]] = defaultdict(list)
    for delivery in iter_message_deliveries(tables):
        groups = repeated if delivery.kind.startswith("kept_") else fresh
        groups[delivery.delivery_round, index[delivery.recipient_id]].append(
            delivery.message_sequence
        )

    def rows(groups: dict[tuple[int, int], list[JsonValue]]) -> list[JsonValue]:
        return [[r, who, messages] for (r, who), messages in sorted(groups.items())]

    return rows(fresh), rows(repeated)


def _details(
    records: Iterable[RequestRecord],
    index: dict[str, int],
    limit: int,
    details: dict[str, JsonValue],
) -> bool:
    """Add the selected turn details in round order until the page limit."""
    if limit <= 0:
        return False
    used = 2
    for record in records:
        if record.participant_id not in index:
            continue
        entry = _detail(record)
        name = f"{record.round}:{index[record.participant_id]}"
        size = len(embedded_json({name: entry}).encode()) - 2 + bool(details)
        if used + size > limit:
            return False
        used += size
        details[name] = entry
    return True


def _objects(value: JsonValue) -> list[dict[str, JsonValue]]:
    return (
        [item for item in value if isinstance(item, dict)]
        if isinstance(value, list)
        else []
    )


def _detail(record: RequestRecord) -> dict[str, JsonValue]:
    body = parse_json(record.request, max_bytes=len(record.request) + 1)
    items = _objects(body.get("input") if isinstance(body, dict) else None)
    current = max(
        (number for number, item in enumerate(items) if item.get("role") == "user"),
        default=-1,
    )
    view = items[current].get("content") if current >= 0 else None
    steps: list[JsonValue] = list(_parts(items[current + 1 :]))
    raw = record.response or b"{}"
    response = parse_json(raw, max_bytes=len(raw) + 1)
    steps.extend(
        _parts(_objects(response.get("output") if isinstance(response, dict) else None))
    )
    return {"view": view if isinstance(view, str) else None, "steps": steps}


def _parts(items: Iterable[dict[str, JsonValue]]) -> Iterator[JsonValue]:
    """Return calls, results, and texts in order, without reasoning items."""
    for item in items:
        kind = item.get("type")
        if kind == "function_call":
            yield {
                "call": item.get("name"),
                "arguments": item.get("arguments"),
                "id": item.get("call_id"),
            }
        elif kind == "function_call_output":
            yield {"result": item.get("output"), "id": item.get("call_id")}
        elif kind == "message":
            content = item.get("content")
            texts = [
                str(part.get("text"))
                for part in (content if isinstance(content, list) else [])
                if isinstance(part, dict) and part.get("type") == "output_text"
            ]
            if texts:
                yield {"text": "\n".join(texts)}


__all__ = ["DEFAULT_DETAIL_BYTES", "VIEW_FORMAT", "view_data"]
