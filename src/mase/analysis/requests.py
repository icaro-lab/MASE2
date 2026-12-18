"""Stream model requests and responses from verified evidence.

Transcripts are a readable copy of the requests that the accounting log
retains byte for byte. A study can analyse the exact requests directly, with
or without transcript files, one request at a time.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path
from typing import Literal

from mase.application import RunResult
from mase.input_errors import InputError, InputReason
from mase.provider_schemas import DispatchRecord, input_tokens
from mase.run_artifacts import read_private
from mase.run_costs import response_sources
from mase.run_layout import RunLayout, RunPath, run_directory
from mase.run_manifest import MAX_RUN_MANIFEST_BYTES
from mase.run_provenance import checked_requests, read_manifest, require_build
from mase.verify.accounting import CheckedLedger, VerifiedAccounting, verify_logs


@dataclass(frozen=True, slots=True)
class RequestRecord:
    """Hold one retained model request, its final state, and its exact bytes.

    `response` holds the provider's response bytes, or None when no response
    was retained. Token counts come from the provider's reported usage; until then,
    `input_tokens` is the count MASE used to reserve the cost.
    """

    dispatch_id: str
    participant_id: str
    participant: str
    round: int
    step: int
    attempt: int
    state: str
    request: bytes
    response: bytes | None
    input_tokens: int | None
    output_tokens: int | None
    cost_nanodollars: int | None
    response_source: str | None = None


def iter_requests(
    run: RunPath | RunResult,
    *,
    accounting: RunPath | None = None,
    verification: Literal["full", "evidence"] = "full",
) -> Iterator[RequestRecord]:
    """Verify the run's logs, then yield each model request in the order it began.

    With `"full"`, verification rebuilds every request with this MASE build,
    so it reads only runs of the installed build. `accounting` selects another
    accounting log of the same world, for example one with reconciled charges.
    With `"evidence"`, MASE runs `check_evidence` instead, which reads a run of
    another build with a compatible file format. MASE reads the bodies of
    one request at a time.
    """
    directory = run_directory(run)
    if verification == "evidence":
        if accounting is not None:
            raise ValueError('Another accounting log needs verification="full"')
        checked, names = checked_requests(directory)
        if checked is None:
            raise InputError(InputReason.NO_ACCOUNTING)
        yield from requests_of(
            checked, names, response_sources(list(read_manifest(directory).agents))
        )
        return
    if verification != "full":
        raise ValueError('Verification is "full" or "evidence"')
    layout = RunLayout(directory)
    require_build(read_private(layout.inputs, limit=MAX_RUN_MANIFEST_BYTES))
    source = layout.accounting if accounting is None else Path(accounting)
    if not source.is_file():
        raise InputError(InputReason.NO_ACCOUNTING)
    world, verified = verify_logs(layout.world, source)
    names = {
        str(item.participant_id): item.name for item in world.execution.participants
    }
    yield from requests_of(
        verified, names, response_sources(list(read_manifest(directory).agents))
    )


def _last_responses(
    records: Iterator[DispatchRecord], names: dict[str, str]
) -> Iterator[DispatchRecord]:
    """Select the final response of each turn before loading its body."""
    for _, group in groupby(records, key=lambda item: item.round):
        last: dict[str, DispatchRecord] = {}
        for item in group:
            if item.response_digest is not None:
                last[str(item.participant_id)] = item
        for participant in sorted(last, key=names.__getitem__):
            yield last[participant]


def requests_of(
    checked: VerifiedAccounting | CheckedLedger,
    names: dict[str, str],
    sources: dict[str, str] | None = None,
    *,
    last_per_turn: bool = False,
) -> Iterator[RequestRecord]:
    """Yield the requests of checked accounting, with participant `names`."""
    records = checked.iter_records()
    if last_per_turn:
        records = _last_responses(records, names)
    for record in records:
        identity = str(record.participant_id)
        yield RequestRecord(
            dispatch_id=str(record.dispatch_id),
            response_source=sources.get(identity) if sources is not None else None,
            participant_id=identity,
            participant=names[identity],
            round=record.round,
            step=record.step,
            attempt=record.attempt,
            state=record.state.value,
            request=checked.body(record.request_digest),
            response=None
            if record.response_digest is None
            else checked.body(record.response_digest),
            input_tokens=input_tokens(record),
            output_tokens=None if record.usage is None else record.usage.output_tokens,
            cost_nanodollars=record.cost_nanodollars,
        )
