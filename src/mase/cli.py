"""Run local experiments and inspect the saved evidence."""

import argparse
import asyncio
import importlib
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import cast
from uuid import UUID

from pydantic import TypeAdapter

from mase.analysis.compare import compare_runs
from mase.analysis.io import TableIOError
from mase.analysis.load import verify_study
from mase.analysis.reasoning import iter_reasoning
from mase.analysis.reports import ReportWriter
from mase.analysis.tables import export_tables
from mase.application import RunRequest, TransportFactory, resume_application_async
from mase.authoring_errors import AuthoringError
from mase.capacity_report import capacity_report
from mase.encoding import JsonValue, parse_json
from mase.evidence import verify_world
from mase.evidence_types import InvalidEvidence
from mase.input_errors import (
    InputError,
    InputFileMissing,
    InputReason,
    OutputDirectoryExists,
    RunCheckFailed,
)
from mase.inspection import inspect_run
from mase.provider_types import ProviderUsage
from mase.recipes.action_batches import read_execution_spec, run_action_batches
from mase.retention import delete_run_state
from mase.run_artifacts import private_digest, read_private
from mase.run_checksums import write_checksums
from mase.run_control import (
    export_run_accounting,
    export_run_world,
    pause_run,
    read_run_checkpoint,
    read_run_dispatch,
    read_run_status,
    reconcile_run_response,
    stop_run,
)
from mase.run_costs import saved_costs
from mase.run_exports import export_run
from mase.run_layout import RunLayout
from mase.run_manifest import MAX_RUN_MANIFEST_BYTES, SourceReference
from mase.run_provenance import (
    check_evidence,
    has_transcripts,
    read_manifest,
    require_build,
    verify_run,
)
from mase.schemas import DispatchId
from mase.source_archive import verify_sources
from mase.storage import StoreUnavailable
from mase.study import Study
from mase.verify.accounting import verify_logs
from mase.verify.invariants import InvariantViolation
from mase.viewer import write_view
from mase.viewer.data import DEFAULT_DETAIL_BYTES

MIB = 1024 * 1024


def _guidance(error: BaseException) -> str:
    """Return fixed guidance for an error whose message can hold run content.

    Evidence and provider errors can quote retained or provider text, so the
    command line prints the error type and a fixed sentence only.
    """
    if isinstance(error, InvariantViolation):
        return (
            f"the evidence breaks platform rule {error.invariant}. Do not use "
            "the run; keep its folder for review."
        )
    if isinstance(error, InvalidEvidence):
        return (
            "The saved evidence is invalid or has changed. Compare the files "
            "with checksums.sha256 and keep the folder for review."
        )
    if isinstance(error, StoreUnavailable):
        return "MASE cannot read the working files. Use mase status to check the saved result."
    return "The command failed. Check the input files and the run status."


def _factory(name: str) -> RunRequest:
    module, separator, member = name.partition(":")
    if not separator or not module or not member.isidentifier():
        raise ValueError("Use module:function for the trusted request factory")
    factory = getattr(importlib.import_module(module), member)
    result = factory()
    if not isinstance(result, RunRequest):
        raise ValueError("Request factory must return RunRequest")
    return result


def _read_usage(path: Path) -> ProviderUsage:
    raw = read_private(path, limit=16384)
    parse_json(raw, max_bytes=16384)
    return TypeAdapter[ProviderUsage](ProviderUsage).validate_json(raw)


def _rewrite_reports(
    args: argparse.Namespace, *, transcripts: bool, tables: bool
) -> None:
    """Verify a run once and rewrite its reports, and its tables if selected.

    The command rewrites the reports, so it does not need the retained ones
    to match.
    """
    directory = cast(Path, args.directory)
    writer = ReportWriter(directory, transcripts=transcripts)
    try:
        verified = verify_run(
            directory,
            accounting_path=args.accounting,
            check_reports=False,
            table_budget=None,
            observe=writer.observe,
        )
        if tables:
            export_tables(
                verified.world, verified.accounting, RunLayout(directory).tables
            )
        writer.publish(verified.world, verified.accounting)
    finally:
        writer.discard()
    write_checksums(directory)


@dataclass(frozen=True, slots=True)
class _Exit:
    """Mark a command that printed its own output, with its exit code."""

    code: int


def _directory(command: argparse.ArgumentParser) -> None:
    command.add_argument("directory", type=Path)


def _with_accounting(command: argparse.ArgumentParser) -> None:
    _directory(command)
    command.add_argument("--accounting", type=Path)


def _reasoning_options(command: argparse.ArgumentParser) -> None:
    _with_accounting(command)
    command.add_argument(
        "--verification",
        choices=("full", "evidence"),
        default="full",
        help="Use evidence to check a run made with another build.",
    )
    command.add_argument(
        "--participant", help="Read only the requests of this participant name or ID"
    )
    command.add_argument(
        "--markdown",
        action="store_true",
        help="Print one Markdown section per request instead of JSON Lines",
    )


def _factory_option(command: argparse.ArgumentParser) -> None:
    command.add_argument(
        "--factory",
        required=True,
        help="Use module:function to specify the trusted function that creates the run request.",
    )


def _validate_options(command: argparse.ArgumentParser) -> None:
    command.add_argument("spec", type=Path)


def _validate(args: argparse.Namespace) -> object:
    return {"execution_id": str(read_execution_spec(args.spec).execution_id)}


def _capacity_options(command: argparse.ArgumentParser) -> None:
    _factory_option(command)
    command.add_argument("--measured", type=Path, help="A verified run to measure")
    command.add_argument(
        "--directory", type=Path, help="Parent folder of the planned run"
    )
    command.add_argument("--json", action="store_true", help="Print JSON")


def _capacity(args: argparse.Namespace) -> object:
    report = capacity_report(
        _factory(args.factory), measured=args.measured, directory=args.directory
    )
    if not args.json:
        print(report.markdown(), end="")
        return _Exit(0)
    return report.model_dump(mode="json")


def _run_options(command: argparse.ArgumentParser) -> None:
    command.add_argument("spec", type=Path)
    command.add_argument("--policies", type=Path, required=True)
    command.add_argument("--output", type=Path, required=True)


def _run(args: argparse.Namespace) -> object:
    result = run_action_batches(args.spec, args.policies, args.output)
    print(result.status.model_dump_json())
    return _Exit(int(result.failed))


def _status(args: argparse.Namespace) -> object:
    output = inspect_run(args.directory, limit=1)
    if RunLayout(args.directory).database.exists():
        working: JsonValue
        try:
            working = asdict(read_run_status(args.directory))
        except StoreUnavailable:
            # A run that failed before its world started has an empty store.
            # status.json still reports it.
            working = {"available": False}
        output["working"] = working
    return output


def _inspect_options(command: argparse.ArgumentParser) -> None:
    _with_accounting(command)
    command.add_argument("--participant")
    command.add_argument("--round", type=int, dest="round_number")
    command.add_argument("--content", action="store_true")
    command.add_argument("--limit", type=int, default=200)
    command.add_argument("--offset", type=int, default=0)


def _inspect(args: argparse.Namespace) -> object:
    return inspect_run(
        args.directory,
        participant=args.participant,
        round_number=args.round_number,
        content=args.content,
        limit=args.limit,
        offset=args.offset,
        accounting_path=args.accounting,
    )


def _verify(args: argparse.Namespace) -> object:
    directory = cast(Path, args.directory)
    world = verify_world(
        RunLayout(directory).world if directory.is_dir() else directory
    )
    return {"world_digest": world.world_digest}


def _verify_accounting(args: argparse.Namespace) -> object:
    layout = RunLayout(args.directory)
    if args.accounting is None and not layout.accounting.exists():
        raise InputError(InputReason.NO_ACCOUNTING)
    _, accounting = verify_logs(layout.world, args.accounting or layout.accounting)
    return accounting.summary()


def _verify_run(args: argparse.Namespace) -> object:
    verified = verify_run(
        args.directory, accounting_path=args.accounting, table_budget=None
    )
    return {
        "world_digest": verified.world.world_digest,
        "costs": asdict(saved_costs(args.directory, verified.status)),
        "score_present": verified.score_matches_inputs is not None,
        "score_matches_inputs": verified.score_matches_inputs,
        "tables_match_inputs": verified.tables_match_inputs,
        "reports_match_inputs": verified.reports_match_inputs,
    }


def _verify_evidence(args: argparse.Namespace) -> object:
    return asdict(check_evidence(args.directory))


def _study_options(command: argparse.ArgumentParser) -> None:
    _directory(command)
    command.add_argument(
        "--complete",
        action="store_true",
        help="Require an accepted result for every planned or recorded replicate",
    )
    command.add_argument(
        "--log-sha256",
        help="Compare attempts.jsonl with a separately saved SHA-256 checksum",
    )


def _verify_study(args: argparse.Namespace) -> object:
    """Check an existing study without changing its files."""
    study = Study.read(args.directory)
    path = study.directory / "attempts.jsonl"
    before = private_digest(path) if path.exists() else None
    if args.log_sha256 is not None and before != args.log_sha256.lower():
        raise RunCheckFailed(
            "The attempt log does not match the supplied SHA-256 checksum."
        )
    try:
        loaded = verify_study(study)
    except (RunCheckFailed, InputError):
        raise
    except ValueError as exc:
        raise RunCheckFailed(
            "The study records disagree or are unreadable. Check the attempt log and the original run folders."
        ) from exc
    if before != (private_digest(path) if path.exists() else None):
        raise RunCheckFailed(
            "The attempt log changed during verification. Check the study again."
        )
    missing: list[str] = []
    pending: list[str] = []
    replaced: list[str] = []
    unfinished: list[str] = []
    for item in loaded.runs:
        folder = study.directory / item.row.path
        key = str(item.row.execution_id)
        if (
            item.replaced_pending
            and item.row.status == "pending"
            and not (folder / "status.json").is_file()
            and (not folder.exists() or (folder / "run.json").is_file())
        ):
            replaced.append(key)
        elif item.row.status == "pending" and not folder.exists():
            pending.append(key)
        elif not folder.is_dir() or not (folder / "run.json").is_file():
            missing.append(key)
        elif not (folder / "status.json").is_file():
            pending.append(key)
        elif item.row.status in {"pending", "paused", "blocked", "suspended"}:
            unfinished.append(key)
    complete = (
        bool(loaded.counts)
        and not (missing or pending or unfinished)
        and all(item.missing == 0 for item in loaded.counts)
    )
    report = {
        "study": study.info.id,
        "format": study.info.schema_version,
        "max_attempts": study.info.max_attempts,
        "log_sha256": before,
        "complete": complete,
        "missing_runs": missing,
        "pending_runs": pending,
        "replaced_pending_runs": replaced,
        "unfinished_runs": unfinished,
        "conditions": [
            {
                "condition": item.condition,
                "cells": item.cells,
                "attempts": item.attempts,
                "accepted": item.accepted,
                "missing": item.missing,
            }
            for item in loaded.counts
        ],
    }
    if args.complete and not complete:
        print(json.dumps(report))
        print(
            "Study incomplete. Check missing or unfinished runs and accepted results.",
            file=sys.stderr,
        )
        return _Exit(1)
    return report


def _compare_options(command: argparse.ArgumentParser) -> None:
    command.add_argument("directories", type=Path, nargs="+", metavar="DIRECTORY")
    command.add_argument("--json", action="store_true")


def _compare(args: argparse.Namespace) -> object:
    comparison = compare_runs(args.directories)
    if args.json:
        return comparison.to_json()
    print(comparison.to_text(), end="")
    return _Exit(0)


def _verify_sources(args: argparse.Namespace) -> object:
    # Source checks do not depend on the build, so read only the source
    # reference of run.json.
    layout = RunLayout(args.directory)
    raw = parse_json(
        read_private(layout.inputs, limit=MAX_RUN_MANIFEST_BYTES),
        max_bytes=MAX_RUN_MANIFEST_BYTES,
    )
    reference = SourceReference.model_validate(
        raw.get("sources") if isinstance(raw, dict) else None
    )
    run = raw.get("run") if isinstance(raw, dict) else None
    attempt = isinstance(run, dict) and run.get("attempt") is not None
    return verify_sources(
        reference.directory(args.directory, attempt=attempt)
    ).model_dump(mode="json")


def _tables(args: argparse.Namespace) -> object:
    transcripts = has_transcripts(read_manifest(args.directory), args.directory)
    _rewrite_reports(args, transcripts=transcripts, tables=True)
    return {"completed": True}


def _transcripts(args: argparse.Namespace) -> object:
    _rewrite_reports(args, transcripts=True, tables=False)
    return {"completed": True}


def _reasoning(args: argparse.Namespace) -> object:
    selected = cast(str | None, args.participant)
    printed = 0
    for record in iter_reasoning(
        args.directory, accounting=args.accounting, verification=args.verification
    ):
        request = record.request
        if selected is not None and selected not in {
            request.participant,
            request.participant_id,
        }:
            continue
        printed += 1
        if args.markdown:
            # The title comes before the first section; a blank line before
            # each later one.
            print("# Provider reasoning\n" if printed == 1 else "")
            print(record.to_markdown(), end="")
            continue
        output = {
            "dispatch_id": request.dispatch_id,
            "participant_id": request.participant_id,
            "participant": request.participant,
            "round": request.round,
            "step": request.step,
            "attempt": request.attempt,
            "state": request.state,
            "availability": record.availability,
            "response_status": record.response_status,
            "incomplete_reason": record.incomplete_reason,
            "reasoning_tokens": record.reasoning_tokens,
            "items": [asdict(item) for item in record.items],
            "error": record.error,
            "issues": [asdict(issue) for issue in record.issues],
        }
        print(json.dumps(output, ensure_ascii=False))
    if selected is not None and not printed:
        print("The run has no model request of this participant.", file=sys.stderr)
        return _Exit(1)
    return _Exit(0)


def _export_options(command: argparse.ArgumentParser) -> None:
    _directory(command)
    command.add_argument("--output", type=Path, required=True)
    command.add_argument("--accounting-only", action="store_true")


def _export(args: argparse.Namespace) -> object:
    identity = (
        export_run_accounting(args.directory, args.output)
        if args.accounting_only
        else export_run_world(args.directory, args.output)
    )
    return {"digest": identity}


def _export_run_options(command: argparse.ArgumentParser) -> None:
    _directory(command)
    command.add_argument("--output", type=Path, required=True)


def _export_run(args: argparse.Namespace) -> object:
    export_run(args.directory, args.output)
    return {"completed": True}


def _view_options(command: argparse.ArgumentParser) -> None:
    _directory(command)
    command.add_argument("--output", type=Path, required=True)
    command.add_argument(
        "--verification",
        choices=("full", "evidence", "files"),
        default="full",
        help="Choose how to check the run. The files option omits turn details.",
    )
    command.add_argument(
        "--detail-mib",
        type=_detail_mib,
        default=DEFAULT_DETAIL_BYTES // MIB,
        help="Size of the turn details in the page, in MiB (1 to 1024)",
    )


def _detail_mib(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        value = 0
    if not 1 <= value <= 1024:
        raise argparse.ArgumentTypeError("Use a whole number from 1 to 1024")
    return value


def _view(args: argparse.Namespace) -> object:
    write_view(
        args.directory,
        args.output,
        verification=args.verification,
        detail_bytes=args.detail_mib * MIB,
    )
    return {"completed": True}


def _delete(args: argparse.Namespace) -> object:
    delete_run_state(args.directory, accounting_path=args.accounting)
    return {"completed": True}


def _pause(args: argparse.Namespace) -> object:
    return asdict(pause_run(args.directory))


def _checkpoint(args: argparse.Namespace) -> object:
    return read_run_checkpoint(args.directory).model_dump(mode="json")


def _dispatch_options(command: argparse.ArgumentParser) -> None:
    _directory(command)
    command.add_argument("--dispatch-id", type=UUID, required=True)


def _dispatch(args: argparse.Namespace) -> object:
    return read_run_dispatch(args.directory, DispatchId(args.dispatch_id)).model_dump(
        mode="json"
    )


def _reconcile_options(command: argparse.ArgumentParser) -> None:
    _dispatch_options(command)
    command.add_argument("--response", type=Path, required=True)
    command.add_argument("--status-code", type=int, default=200)
    command.add_argument("--request-id")
    command.add_argument("--usage", type=Path)
    command.add_argument("--usage-evidence")


def _reconcile(args: argparse.Namespace) -> object:
    return reconcile_run_response(
        args.directory,
        DispatchId(args.dispatch_id),
        read_private(args.response, limit=64 * 1024 * 1024),
        usage=None if args.usage is None else _read_usage(args.usage),
        status_code=args.status_code,
        request_id=args.request_id,
        usage_evidence=args.usage_evidence,
    ).model_dump(mode="json")


def _stop_options(command: argparse.ArgumentParser) -> None:
    _directory(command)
    command.add_argument("--reason", default="operator")


def _stop(args: argparse.Namespace) -> object:
    return asdict(stop_run(args.directory, args.reason))


def _resume_options(command: argparse.ArgumentParser) -> None:
    _directory(command)
    _factory_option(command)
    command.add_argument("--unknown", choices=("block", "skip"), default="block")
    command.add_argument(
        "--transport-factory",
        action="append",
        default=[],
        metavar="PROVIDER=MODULE:FUNCTION",
    )
    command.add_argument("--allow-network", action="store_true")


def _transport_factories(bindings: Sequence[str]) -> dict[str, TransportFactory]:
    factories: dict[str, TransportFactory] = {}
    for binding in bindings:
        provider, equal, location = binding.partition("=")
        module, colon, member = location.partition(":")
        if not equal or not colon or provider in factories or not member.isidentifier():
            raise ValueError("Use one PROVIDER=MODULE:FUNCTION per transport")
        callback = getattr(importlib.import_module(module), member)
        if not callable(callback):
            raise ValueError("Transport factory must be callable")
        factories[provider] = cast(TransportFactory, callback)
    return factories


def _resume(args: argparse.Namespace) -> object:
    factories = _transport_factories(args.transport_factory)
    result = asyncio.run(
        resume_application_async(
            _factory(args.factory),
            args.directory,
            unknown_on_resume=args.unknown,
            transport_factories=factories or None,
            allow_network=args.allow_network,
        )
    )
    manifest = read_manifest(result.directory)
    if manifest.sources.scope == "study":
        root = result.directory.parents[3 if manifest.run.attempt else 2]
        if (root / "study.json").is_file():
            study = Study.read(root)
            if study.info.id != manifest.run.study:
                raise ValueError("Run belongs to another study")
            study.refresh(manifest.run.execution_id)
    print(json.dumps(result.status.model_dump(mode="json")))
    return _Exit(int(result.failed))


@dataclass(frozen=True, slots=True)
class _Command:
    """Name the help text, the options, and the handler of one command.

    `world` marks a command that reads the exported world log with the
    installed build.
    """

    help: str
    run: Callable[[argparse.Namespace], object]
    options: Callable[[argparse.ArgumentParser], None] = _directory
    world: bool = False


_COMMANDS: dict[str, _Command] = {
    "validate": _Command("Validate a specification", _validate, _validate_options),
    "capacity": _Command(
        "Estimate the resources an experiment needs",
        _capacity,
        _capacity_options,
    ),
    "run": _Command("Run the actions listed in a JSON file", _run, _run_options),
    "status": _Command("Show the saved result and current progress", _status),
    "inspect": _Command("Inspect the events of a run", _inspect, _inspect_options),
    "verify": _Command("Verify world evidence", _verify, world=True),
    "verify-accounting": _Command(
        "Verify provider accounting", _verify_accounting, _with_accounting, True
    ),
    "verify-run": _Command(
        "Check a run and its saved files",
        _verify_run,
        _with_accounting,
        True,
    ),
    "verify-evidence": _Command(
        "Check the logs without replaying the world", _verify_evidence
    ),
    "verify-sources": _Command(
        "Check the project files saved with the run", _verify_sources
    ),
    "verify-study": _Command(
        "Check the attempt log and the runs of a study", _verify_study, _study_options
    ),
    "compare": _Command(
        "List the design fields that differ between runs or studies",
        _compare,
        _compare_options,
    ),
    "tables": _Command(
        "Regenerate analysis tables and transcripts", _tables, _with_accounting, True
    ),
    "transcripts": _Command(
        "Write participant transcripts from verified evidence",
        _transcripts,
        _with_accounting,
        True,
    ),
    "reasoning": _Command(
        "Read provider reasoning as JSON Lines or Markdown",
        _reasoning,
        _reasoning_options,
        True,
    ),
    "view": _Command("Write a page that shows a verified run", _view, _view_options),
    "export": _Command(
        "Save a copy of the world log or accounting log", _export, _export_options
    ),
    "export-run": _Command(
        "Copy a run with its source files", _export_run, _export_run_options, True
    ),
    "delete": _Command(
        "Remove working files after checking the evidence", _delete, _with_accounting
    ),
    "pause": _Command("Request a pause after the current round", _pause),
    "checkpoint": _Command("Show the last saved checkpoint", _checkpoint),
    "dispatch": _Command(
        "Look up a provider request by its ID", _dispatch, _dispatch_options
    ),
    "reconcile-response": _Command(
        "Record a response you received separately", _reconcile, _reconcile_options
    ),
    "stop": _Command("Stop the run and prevent further actions", _stop, _stop_options),
    "resume": _Command(
        "Resume the run using a trusted project function", _resume, _resume_options
    ),
}


def _check_world(directory: Path, *, same_build: bool) -> None:
    """Refuse a world command for a run without world evidence.

    With `same_build`, also refuse a run of another build. The evidence check
    reads such a run with its own format checks.
    """
    layout = RunLayout(directory)
    if directory.is_dir() and not layout.world.exists():
        raise InputError(InputReason.NO_WORLD_EVIDENCE)
    if same_build and layout.inputs.is_file():
        # Evidence of another build can fail the current format checks for
        # reasons that say nothing about its integrity.
        require_build(read_private(layout.inputs, limit=MAX_RUN_MANIFEST_BYTES))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for name, command in _COMMANDS.items():
        command.options(
            commands.add_parser(name, help=command.help, description=command.help)
        )
    args = parser.parse_args(argv)
    command = _COMMANDS[args.action]
    try:
        if command.world:
            _check_world(
                args.directory,
                same_build=getattr(args, "verification", "full") == "full",
            )
        output = command.run(args)
        if isinstance(output, _Exit):
            return output.code
        print(json.dumps(output, ensure_ascii=False))
    except (InputError, InputFileMissing, OutputDirectoryExists) as error:
        # These messages are fixed guidance without input values.
        parser.exit(1, f"{error.reason.value}: {error}\n")
    except AuthoringError as error:
        # Declared names are the only values in these messages.
        parser.exit(1, f"{error.reason.value}: {error}\n")
    except (RunCheckFailed, TableIOError) as error:
        # These messages are fixed sentences that name the failed check.
        parser.exit(1, f"{type(error).__name__}: {error}\n")
    except (ValueError, OSError, RuntimeError) as error:
        parser.exit(1, f"{type(error).__name__}: {_guidance(error)}\n")
    except KeyboardInterrupt:
        parser.exit(130, "The run stopped. Check the saved status.\n")
    return 0
