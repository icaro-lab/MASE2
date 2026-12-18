"""Retain response diagnostics for every attempt of a model step."""

from collections.abc import Callable, Sequence

from mase.encoding import JsonValue
from mase.provider import ProviderJournal
from mase.provider_errors import ProtocolError, http_error
from mase.schemas import DispatchId


def step_diagnostics(
    journal: ProviderJournal,
    dispatches: Sequence[DispatchId],
    check: Callable[[bytes], object],
) -> list[JsonValue]:
    """Bind fixed parser codes to the retained responses that caused them."""
    diagnostics: list[JsonValue] = []
    for identity in dispatches:
        record = journal.get(identity)
        if record is None:
            raise RuntimeError("Step dispatch is missing")
        body = journal.response(record)
        # Bytes before a timeout or a broken connection are an incomplete
        # response, not a response shape; the record's reason names the fault.
        if body is None or not record.response_complete:
            continue
        error: ProtocolError | None = None
        if record.http_status != 200:
            error = http_error(body)
        else:
            try:
                check(body)
            except ProtocolError as exc:
                error = exc
        if error is not None:
            diagnostics.append({"dispatch_id": str(identity), **error.diagnostic()})
    return diagnostics
