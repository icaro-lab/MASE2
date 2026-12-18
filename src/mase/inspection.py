"""Inspect retained run metadata and evidence without executing project code."""

from dataclasses import asdict
from pathlib import Path

from mase.encoding import JsonValue
from mase.evidence_types import evidence_object
from mase.input_errors import InputError
from mase.run_artifacts import read_private
from mase.run_costs import saved_costs
from mase.run_layout import RunLayout
from mase.run_manifest import MAX_RUN_MANIFEST_BYTES
from mase.run_outcomes import MAX_STATUS_BYTES, RunStatus
from mase.run_provenance import read_manifest, require_build, verify_run
from mase.schema_types import decode_wire_model
from mase.verify.accounting import verify_logs


def inspect_run(
    directory: Path,
    *,
    participant: str | None = None,
    round_number: int | None = None,
    content: bool = False,
    limit: int = 200,
    offset: int = 0,
    accounting_path: Path | None = None,
) -> dict[str, JsonValue]:
    """Return bounded event summaries and separate file and report issues.

    Content is protected research evidence. Callers must explicitly request it.
    Verification errors remain visible even when status metadata can be read.
    """
    if (
        type(limit) is not int
        or not 1 <= limit <= 1000
        or type(offset) is not int
        or offset < 0
    ):
        raise ValueError(
            "Inspection requires a limit from 1 to 1000 and a nonnegative offset"
        )
    layout = RunLayout(directory)
    result: dict[str, JsonValue] = {"issues": [], "events": []}
    issues: list[JsonValue] = []
    result["issues"] = issues
    try:
        require_build(read_private(layout.inputs, limit=MAX_RUN_MANIFEST_BYTES))
    except InputError as error:
        issues.append({"component": "inputs", "reason": error.reason.value})
    except (ValueError, OSError):
        # The manifest read below reports a missing or malformed file.
        pass
    try:
        manifest = read_manifest(directory)
        result["execution_id"] = str(manifest.spec.execution_id)
        result["project"] = manifest.project.model_dump(mode="json")
    except (ValueError, OSError) as error:
        issues.append({"component": "inputs", "error_type": type(error).__name__})
    try:
        status = decode_wire_model(
            RunStatus,
            read_private(layout.status, limit=MAX_STATUS_BYTES),
            max_bytes=MAX_STATUS_BYTES,
        )
        result["status"] = status.model_dump(mode="json")
    except (ValueError, OSError) as error:
        issues.append({"component": "status", "error_type": type(error).__name__})
    if not layout.world.exists():
        issues.append({"component": "world", "reason": "not_exported"})
        return result
    verified = None
    try:
        verified = verify_run(
            directory,
            accounting_path=accounting_path,
            check_reports=False,
            table_budget=None,
        )
        costs = saved_costs(directory, verified.status)
        result["costs"] = asdict(costs)
        result["score_present"] = verified.score_matches_inputs is not None
        result["score_matches_inputs"] = verified.score_matches_inputs
        result["tables_match_inputs"] = verified.tables_match_inputs
        if verified.score is not None:
            result["score"] = verified.score.model_dump(mode="json")
    except (ValueError, OSError) as error:
        issues.append({"component": "run", "error_type": type(error).__name__})
    try:
        # A run that failed its other checks still has its evidence checked.
        account = accounting_path or layout.accounting
        world, accounting = (
            (verified.world, verified.accounting)
            if verified is not None
            else verify_logs(layout.world, account if account.exists() else None)
        )
        result["world_digest"] = world.world_digest
        rows: list[JsonValue] = []
        selected = 0
        for event in world.events():
            payload = evidence_object(event["payload"])
            actor = payload.get("participant_id")
            event_round = payload.get("round")
            action_id = None
            if event["kind"] == "action":
                action = evidence_object(payload["action"])
                result_record = evidence_object(payload["result"])
                actor = action["participant_id"]
                action_id = action["action_id"]
                event_round = result_record["round"]
            if participant is not None and actor != participant:
                continue
            if round_number is not None and event_round != round_number:
                continue
            if selected >= offset and len(rows) < limit:
                row: dict[str, JsonValue] = {
                    "sequence": event["sequence"],
                    "kind": event["kind"],
                }
                if actor is not None:
                    row["participant_id"] = actor
                if event_round is not None:
                    row["round"] = event_round
                if action_id is not None:
                    row["action_id"] = action_id
                if content:
                    row["payload"] = payload
                rows.append(row)
            selected += 1
        result["events"] = rows
        result["matching_events"] = selected
        if accounting is not None:
            result["accounting"] = accounting.summary()
    except (ValueError, OSError) as error:
        issues.append({"component": "evidence", "error_type": type(error).__name__})
    return result
