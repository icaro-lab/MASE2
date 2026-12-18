"""Report the size of a declared run before it runs.

The report has three sections, kept apart because they mean different things:

1. Declared counts follow exactly from the declaration.
2. Upper bounds hold under the assumptions that each bound lists.
3. Measured maxima come from a fixture or pilot run, with that run named.

Some quantities have no static bound in this report. Measured sizes describe
their retained run; another model run can produce different sizes.
"""

from collections import Counter
from pathlib import Path
from typing import Literal

from pydantic import Field

from mase.analysis.io import read_manifest
from mase.application import RunRequest, RunResult
from mase.capacity import EFFECT_PART_BYTES
from mase.declaration import split
from mase.encoding import canonical_bytes
from mase.evidence_types import evidence_array, evidence_object
from mase.openrouter_protocol import BOUND_BASE_TOKENS, input_token_bound
from mase.provider_schemas import ProviderAccount
from mase.provider_types import OpenRouterTarget, maximum_cost_nanodollars
from mase.run_layout import RunLayout, RunPath, run_directory
from mase.run_provenance import verify_run
from mase.schema_types import MAX_SAFE_INTEGER, WireModel
from mase.schemas import (
    ExecutionSpec,
    ParticipantId,
    ParticipantMode,
)
from mase.storage import resolve_evidence_capacity
from mase.verify.world import ReplayItem
from mase.view.tools import tool_set
from mase.world.access import expand
from mase.world.actions import custom_bindings
from mase.world.resources import ChannelFactory
from mase.world.rounds import initial_effects
from mase.world.rules import RuleContext

NOTE = (
    "Measured sizes describe the retained run. Another model run can produce "
    "different sizes. Some static bounds are unavailable; measure a fixture run."
)
# Metadata allowance for the conditional accounting bound.
_EVENT_OVERHEAD = 2048
# Base64 makes a retained body this many times larger.
_BASE64 = 4 / 3


class Bound(WireModel):
    """Hold one upper bound with the assumptions under which it holds."""

    value: int
    unit: Literal["bytes", "rows", "messages", "deliveries", "requests"]
    assumptions: tuple[str, ...]


class ChannelAudience(WireModel):
    """Count a declared channel's readers at the start and at most."""

    initial_readers: int
    most_readers: int


class DeclarationSizes(WireModel):
    """Measure the declaration as MASE stores it."""

    spec_bytes: int
    stored_spec_bytes: int
    schedule_parts: int
    creation_event_bytes: int
    # The effects that create the declared world, and the events that hold them.
    initial_world_bytes: int
    initial_world_events: int


class DeclaredCounts(WireModel):
    """Hold counts that follow exactly from the declaration."""

    participants: dict[str, int]
    rounds: int
    # Participant name -> rounds in which it can take a turn.
    active_rounds: dict[str, int]
    model_turns: int
    action_opportunities: int
    channels: dict[str, ChannelAudience]
    declaration: DeclarationSizes


class UpperBounds(WireModel):
    """Hold bounds and their assumptions; None marks an unavailable bound."""

    messages: Bound
    # Channel message occurrences, including newcomer history when available.
    deliveries: Bound | None
    largest_view: Bound | None
    largest_request: Bound
    model_requests: Bound
    accounting_log: Bound
    world_log: Bound | None
    table_rows: dict[str, Bound | None]


class MeasuredMaxima(WireModel):
    """Hold sizes measured in one verified run, with the run that gave them."""

    run: str
    execution_id: str
    largest_view_bytes: int
    largest_request_bytes: int
    input_tokens_by_participant: dict[str, int] = Field(default_factory=dict)
    largest_response_bytes: int
    largest_record_bytes: int
    model_requests: int
    evidence_bytes: dict[str, int]
    table_rows: dict[str, int]
    table_bytes: dict[str, int]


class Reservation(WireModel):
    """Bound what one request of a provider participant reserves, in nanodollars.

    `least` is the reservation of the smallest possible request: the output
    limit and almost no input. `most` prices the input at `basis`: the target's
    input limit, or the largest request of a measured run.
    """

    least: int
    most: int
    basis: Literal["input_limit", "measured_request"]


class CapacityReport(WireModel):
    """Report declared counts, upper bounds, and optional measured maxima."""

    declared: DeclaredCounts
    bounds: UpperBounds
    measured: MeasuredMaxima | None = None
    evidence_capacity_bytes: int | None = None
    # What one request of each provider participant reserves, by name.
    request_reservations: dict[str, Reservation] = Field(default_factory=dict)
    request_timeout_seconds: dict[str, float] = Field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    note: str = NOTE

    def markdown(self) -> str:
        """Return the report as Markdown with the three sections apart."""
        lines = ["# Capacity report", "", self.note, "", "## Declared counts", ""]
        declared = self.declared
        lines += [
            f"- Rounds: {declared.rounds}",
            "- Participants: "
            + ", ".join(
                f"{mode} {count}" for mode, count in declared.participants.items()
            ),
            f"- Scheduled model turns: {declared.model_turns}",
            f"- Action opportunities: {declared.action_opportunities}",
            f"- Stored spec: {declared.declaration.stored_spec_bytes} bytes in the "
            f"creation event, {declared.declaration.schedule_parts} schedule parts",
            f"- Initial world: {declared.declaration.initial_world_bytes} bytes in "
            f"{declared.declaration.initial_world_events} events",
        ]
        for name, seconds in self.request_timeout_seconds.items():
            lines.append(f"- {name} has at most {seconds:g} seconds per request.")
        for name, audience in declared.channels.items():
            lines.append(
                f"- Channel {name}: {audience.initial_readers} readers at the start, "
                f"at most {audience.most_readers}"
            )
        lines += ["", "## Upper bounds", ""]
        bounds = self.bounds
        named = {
            "Messages": bounds.messages,
            "Deliveries": bounds.deliveries,
            "Largest view": bounds.largest_view,
            "Largest request": bounds.largest_request,
            "Model requests": bounds.model_requests,
            "Accounting log": bounds.accounting_log,
            "World log": bounds.world_log,
            **{f"Rows of {table}": bound for table, bound in bounds.table_rows.items()},
        }
        for label, bound in named.items():
            if bound is None:
                lines.append(f"- {label}: unavailable; measure a fixture run.")
                continue
            lines.append(f"- {label}: at most {bound.value} {bound.unit}")
            lines.extend(f"  - Assumes: {item}" for item in bound.assumptions)
        groups: dict[tuple[int, int, str], list[str]] = {}
        for name, item in self.request_reservations.items():
            groups.setdefault((item.most, item.least, item.basis), []).append(name)
        for (most, least, basis), names in sorted(groups.items(), reverse=True):
            lines.append(
                f"- Reservation of one request of {_names(names)}: at least "
                f"{_usd(least)}, at most {_usd(most)}"
            )
            lines.append(
                "  - Assumes: "
                + (
                    "input at max_input_tokens; measure a fixture run for a "
                    "closer bound"
                    if basis == "input_limit"
                    else "input as large as the largest measured request"
                )
            )
        lines += ["", "## Measured maxima", ""]
        if self.measured is None:
            lines.append("No run was measured.")
        else:
            measured = self.measured
            lines += [
                f"- Run: {measured.run} ({measured.execution_id})",
                f"- Largest view: {measured.largest_view_bytes} bytes",
                f"- Largest request: {measured.largest_request_bytes} bytes",
                f"- Largest response: {measured.largest_response_bytes} bytes",
                f"- Largest record value: {measured.largest_record_bytes} bytes",
                f"- Model requests: {measured.model_requests}",
            ]
            lines.extend(
                f"- {name}: {size} bytes"
                for name, size in measured.evidence_bytes.items()
            )
            lines.extend(
                f"- Table {name}: {measured.table_rows[name]} rows, {size} bytes"
                for name, size in measured.table_bytes.items()
            )
        if self.warnings:
            lines += ["", "## Warnings", ""]
            lines.extend(f"- {item}" for item in self.warnings)
        return "\n".join(lines) + "\n"


def _usd(nanodollars: int) -> str:
    return f"USD {nanodollars / 1_000_000_000:,.6f}"


def _names(names: list[str]) -> str:
    if len(names) <= 3:
        return ", ".join(names)
    return f"{len(names)} participants ({', '.join(names[:3])}, ...)"


def _reservation(account: ProviderAccount, input_tokens: int) -> int:
    """Return what one request of this account reserves for this input."""
    tokens = min(
        input_tokens,
        account.target.max_input_tokens,
        account.price.maximum_input_tokens,
    )
    return maximum_cost_nanodollars(
        account.price,
        input_tokens=tokens,
        output_tokens=account.target.max_output_tokens,
    )


def _range(account: ProviderAccount, measured_input: int | None) -> Reservation:
    """Price the same input count that MASE uses to reserve a request."""
    return Reservation(
        least=_reservation(
            account,
            BOUND_BASE_TOKENS if isinstance(account.target, OpenRouterTarget) else 0,
        ),
        most=_reservation(
            account,
            account.target.max_input_tokens
            if measured_input is None
            else measured_input,
        ),
        basis="input_limit" if measured_input is None else "measured_request",
    )


def _long_prompt_threshold(target: OpenRouterTarget) -> int | None:
    """Return the lowest long-prompt price threshold that the input limit reaches."""
    pricing = target.catalog_record.get("pricing")
    if not isinstance(pricing, dict):
        return None
    overrides = pricing.get("overrides")
    thresholds: list[int] = []
    for item in overrides if isinstance(overrides, list) else []:
        threshold = item.get("min_prompt_tokens") if isinstance(item, dict) else None
        if type(threshold) is int and 0 < threshold <= target.max_input_tokens:
            thresholds.append(threshold)
    return min(thresholds, default=None)


def _budget_warnings(
    request: RunRequest, maxima: MeasuredMaxima | None
) -> tuple[dict[str, Reservation], list[str]]:
    """Return each provider participant's reservation and the budget warnings.

    A budget below the smallest reservation refuses every request. With a
    measured run, a budget below the reservation of the largest measured
    request refuses requests of that size.
    """
    spec = request.spec
    names = {item.participant_id: item.name for item in spec.participants}
    accounts = request.accounts
    payers = {item.payer_id: item for item in spec.provider_payers}
    warnings = request.limit_errors()
    reservations: dict[str, Reservation] = {}
    every: list[str] = []
    large: list[str] = []
    unlimited: list[str] = []
    long_prompt: list[str] = []
    for account in accounts:
        name = names[account.participant_id]
        tokens = maxima.input_tokens_by_participant.get(name) if maxima else None
        if tokens is not None and tokens > account.target.max_input_tokens:
            warnings.append(
                f"The largest measured input for {name} ({tokens} tokens) exceeds max_input_tokens ({account.target.max_input_tokens})."
            )
        item = _range(account, tokens)
        reservations[name] = item
        budget = account.budget.max_cost_nanodollars
        if budget < item.least:
            every.append(f"{name} (budget {_usd(budget)}, at least {_usd(item.least)})")
        elif tokens is not None and budget < item.most:
            large.append(f"{name} (budget {_usd(budget)}, {_usd(item.most)})")
        payer = None if account.payer_id is None else payers.get(account.payer_id)
        if budget >= MAX_SAFE_INTEGER and (
            payer is None or payer.max_cost_nanodollars >= MAX_SAFE_INTEGER
        ):
            unlimited.append(name)
        target = account.target
        if isinstance(target, OpenRouterTarget):
            threshold = _long_prompt_threshold(target)
            if threshold is not None:
                long_prompt.append(
                    f"{name} (max_input_tokens {target.max_input_tokens}, "
                    f"threshold {threshold})"
                )
    if every:
        warnings.append(
            "The cost budgets of these participants are smaller than the "
            "reservation of the smallest request, so MASE refuses every request: "
            f"{_names(every)}. Raise the budget or lower max_output_tokens."
        )
    if large:
        warnings.append(
            "The cost budgets of these participants are smaller than the "
            "reservation of a request as large as the largest measured request, "
            f"so MASE refuses such requests: {_names(large)}. Raise the budget or "
            "lower max_output_tokens."
        )
    for payer in spec.provider_payers:
        members = [
            reservations[names[member]]
            for member in payer.members
            if names.get(member) in reservations
        ]
        if not members:
            continue
        least = max(item.least for item in members)
        most = max(item.most for item in members)
        if payer.max_cost_nanodollars < least:
            warnings.append(
                f"The cost budget of the shared budget {payer.payer_id}, "
                f"{_usd(payer.max_cost_nanodollars)}, is smaller than the "
                f"reservation of the smallest request of its members, {_usd(least)}."
            )
        elif any(
            item.basis == "measured_request" and item.most > payer.max_cost_nanodollars
            for item in members
        ):
            warnings.append(
                f"The cost budget of the shared budget {payer.payer_id}, "
                f"{_usd(payer.max_cost_nanodollars)}, is smaller than the "
                "reservation of a request as large as the largest measured "
                f"request, {_usd(most)}."
            )
    if unlimited:
        warnings.append(
            "These participants have no cost limit, because their cost budget "
            f"is the largest allowed value: {_names(unlimited)}. Set "
            "max_cost_nanodollars from the expected cost with a margin."
        )
    if long_prompt:
        warnings.append(
            "These OpenRouter targets reserve at a long-prompt price, because "
            f"max_input_tokens reaches the price threshold: {_names(long_prompt)}. "
            "Set max_input_tokens below the threshold to reserve at the normal "
            "price."
        )
    return reservations, warnings


def _declared(request: RunRequest) -> DeclaredCounts:
    spec = request.spec
    index = spec.participant_index()
    names = {item.participant_id: item.name for item in spec.participants}
    rounds = spec.active_rounds()
    limits = spec.action_limits()
    ceilings = spec.declared_ceilings()
    channels: dict[str, ChannelAudience] = {}
    for channel in spec.channels:
        initial = (
            len(index.order)
            if channel.public
            else len(
                {
                    holder
                    for holder, right in expand(index, channel.access)
                    if right == "read"
                }
            )
        )
        most = len(
            {
                holder
                for holder, right in ceilings[channel.channel_id]
                if right == "read"
            }
        )
        channels[channel.channel_id] = ChannelAudience(
            initial_readers=initial, most_readers=max(initial, most)
        )
    stored, schedule, parts = split(spec)
    creation: dict[str, object] = {
        "spec": stored,
        "actions": custom_bindings(request.custom_actions),
    }
    if schedule is not None:
        creation["schedule"] = schedule.model_dump(mode="json")
    initial = len(
        canonical_bytes(
            [
                effect.model_dump(mode="json")
                for effect in initial_effects(RuleContext.build(spec, {}))
            ]
        )
    )
    return DeclaredCounts(
        participants=dict(Counter(item.mode.value for item in spec.participants)),
        rounds=spec.rounds,
        active_rounds={names[key]: value for key, value in rounds.items()},
        model_turns=spec.scheduled_model_turns,
        action_opportunities=sum(rounds[key] * limits[key] for key in rounds),
        channels=channels,
        declaration=DeclarationSizes(
            spec_bytes=len(canonical_bytes(spec.model_dump(mode="json"))),
            stored_spec_bytes=len(canonical_bytes(stored)),
            schedule_parts=len(parts),
            creation_event_bytes=len(canonical_bytes(creation)),
            initial_world_bytes=initial,
            initial_world_events=1 + initial // EFFECT_PART_BYTES,
        ),
    )


def _writers(spec: ExecutionSpec) -> set[ParticipantId]:
    """Return the participants that can ever send a message."""
    index = spec.participant_index()
    ceilings = spec.declared_ceilings()
    writers = {
        holder
        for channel in spec.channels
        for holder, right in ceilings[channel.channel_id]
        if right == "write"
    }
    for factory in spec.factories:
        if isinstance(factory, ChannelFactory):
            writers |= {
                holder
                for holder, right in ceilings[factory.factory_id]
                if right == "create"
            }
            writers |= set(index.resolve(factory.allowed_members))
    return writers


def _bounds(request: RunRequest, declared: DeclaredCounts) -> UpperBounds:
    spec = request.spec
    limits = spec.limits
    rounds = spec.active_rounds()
    action_limits = spec.action_limits()
    writers = _writers(spec)
    sends = sum(rounds[key] * action_limits[key] for key in writers)
    audience = max(
        [item.most_readers for item in declared.channels.values()]
        + [
            len(spec.participants)
            for factory in spec.factories
            if isinstance(factory, ChannelFactory)
        ]
        + [1]
    )
    history = any(item.history_for_newcomers for item in spec.channels) or any(
        isinstance(item, ChannelFactory) and item.history_for_newcomers
        for item in spec.factories
    )
    definitions = [
        *request.live_definitions,
        *(item.definition for item in request.controlled_participants),
    ]
    largest_request = max(
        (item.account.target.max_request_bytes for item in definitions), default=0
    )
    largest_response = max(
        (item.account.target.max_response_bytes for item in definitions), default=0
    )
    calls = sum(item.account.budget.max_calls for item in definitions)
    body = largest_request + largest_response
    accounting = int(calls * (body * _BASE64 + 2 * _EVENT_OVERHEAD))
    turns = sum(rounds.values())
    every_send = (
        "every action opportunity of a participant that can write to a "
        "channel sends one message"
    )
    return UpperBounds(
        messages=Bound(value=sends, unit="messages", assumptions=(every_send,)),
        deliveries=None
        if history
        else Bound(
            value=sends * audience,
            unit="deliveries",
            assumptions=(
                every_send,
                "newcomer history is disabled on every channel and channel factory",
                f"every message reaches at most {audience} readers; its sender "
                "may be outside that set",
            ),
        ),
        largest_view=None,
        largest_request=Bound(
            value=largest_request,
            unit="bytes",
            assumptions=("each model target refuses requests above max_request_bytes",),
        ),
        model_requests=Bound(
            value=calls,
            unit="requests",
            assumptions=(
                "each model participant sends at most its budget's max_calls, "
                "including retries",
            ),
        ),
        accounting_log=Bound(
            value=accounting,
            unit="bytes",
            assumptions=(
                "every request has the largest request and response sizes",
                "each body takes its base64 size, an upper bound; repeated values are kept once",
                "account declarations and journal metadata fit within "
                f"{2 * _EVENT_OVERHEAD} bytes per call in the participant budgets",
            ),
        ),
        # Effects and repeated inbox entries have no fixed metadata allowance.
        world_log=None,
        table_rows={
            "actions": Bound(
                value=declared.action_opportunities
                + turns * limits.max_steps_per_turn * limits.max_actions_per_round,
                unit="rows",
                assumptions=(
                    "every opportunity is used, and every model step adds refused "
                    "calls up to the action limit",
                ),
            ),
            "messages": Bound(value=sends, unit="rows", assumptions=(every_send,)),
            # Results, notices, and created resources also produce delivery rows.
            "deliveries": None,
            "turns": Bound(
                value=turns,
                unit="rows",
                assumptions=("one row for each scheduled turn",),
            ),
            "dispatches": Bound(
                value=calls,
                unit="rows",
                assumptions=("one row for each model request",),
            ),
        },
    )


def measure_run(
    run: RunPath | RunResult, *, openrouter: set[str] | None = None
) -> MeasuredMaxima:
    """Measure sizes in a verified run of the installed MASE build."""
    directory = run_directory(run)
    largest_view = largest_record = 0

    def measure(item: ReplayItem) -> None:
        nonlocal largest_view, largest_record
        event, content = item
        if event["kind"] == "observation.delivered" and content is not None:
            largest_view = max(largest_view, len(canonical_bytes(content)))
        for raw in evidence_array(evidence_object(event["payload"]).get("effects", [])):
            effect = evidence_object(raw)
            if effect.get("kind") == "record.changed":
                largest_record = max(
                    largest_record, len(canonical_bytes(effect.get("value")))
                )

    # The replay that verifies the world log also yields the view content.
    verified = verify_run(
        directory, check_reports=False, table_budget=None, observe=measure
    )
    requests = responses = count = 0
    inputs: dict[str, int] = {}
    names = {p.participant_id: p.name for p in verified.world.execution.participants}
    if verified.accounting is not None:
        for record in verified.accounting.iter_records():
            count += 1
            requests = max(requests, record.request_bytes)
            name = names[record.participant_id]
            # The journal already holds the count used for admission. Recompute
            # only when estimating OpenRouter costs from a different provider.
            tokens = record.input_tokens
            if (
                openrouter
                and name in openrouter
                and record.count_method != "byte_bound"
            ):
                tokens = input_token_bound(
                    verified.accounting.body(record.request_digest)
                )
            if tokens is not None:
                inputs[name] = max(inputs.get(name, 0), tokens)
            responses = max(responses, record.response_bytes)
    layout = RunLayout(directory)
    manifest = read_manifest(layout.tables)
    evidence = {
        path.name: path.stat().st_size
        for path in (layout.world, layout.accounting)
        if path.is_file()
    }
    return MeasuredMaxima(
        run=directory.name,
        execution_id=str(verified.world.execution_id),
        largest_view_bytes=largest_view,
        largest_request_bytes=requests,
        input_tokens_by_participant=inputs,
        largest_response_bytes=responses,
        largest_record_bytes=largest_record,
        model_requests=count,
        evidence_bytes=evidence,
        table_rows={name: item.rows for name, item in manifest.tables.items()},
        table_bytes={name: item.bytes for name, item in manifest.tables.items()},
    )


def capacity_report(
    request: RunRequest,
    *,
    measured: RunPath | RunResult | None = None,
    directory: RunPath | None = None,
) -> CapacityReport:
    """Return the capacity report of a run request.

    `measured` names a verified run, for example a fixture run of the same
    declaration, whose sizes fill the third section. `directory` names the
    parent folder of the planned run; with it, the report resolves the
    evidence capacity and warns when a bound exceeds it.
    """
    declared = _declared(request)
    bounds = _bounds(request, declared)
    capacity = (
        None
        if directory is None
        else resolve_evidence_capacity(
            request.spec.limits.max_evidence_bytes, Path(directory)
        )
    )
    warnings: list[str] = []
    if capacity is not None:
        for name, bound in (
            ("accounting log", bounds.accounting_log),
            ("world log", bounds.world_log),
        ):
            if bound is None:
                warnings.append(
                    f"The {name} has no static byte bound. Measure a fixture run "
                    "before choosing the evidence capacity."
                )
            elif bound.value > capacity:
                warnings.append(
                    f"The {name} bound, {bound.value} bytes, exceeds the evidence "
                    f"capacity of {capacity} bytes. The run stops with "
                    "storage_exhausted if it reaches the capacity."
                )
    if (
        any(item.mode is ParticipantMode.LIVE for item in request.spec.participants)
        and not request.transcripts
    ):
        warnings.append(
            "Transcripts are off; write them later with `mase transcripts`."
        )
    if request.spec.view.strict:
        loose = sorted(
            {
                str(item["name"])
                for definition in request.live_definitions
                for item in tool_set(
                    request.spec,
                    request.custom_actions,
                    definition.account.participant_id,
                ).definitions
                if item["strict"] is False
            }
        )
        if loose:
            warnings.append(
                "Strict decoding does not apply to these tools, because their "
                f"schemas allow optional or free-form values: {', '.join(loose)}. "
                "The provider does not constrain a call of these tools, so a "
                "call can fail to fit its schema; MASE then refuses it in the "
                "turn. The world still checks every call."
            )
    maxima = None
    if measured is not None:
        routes = {
            request.spec.participant(a.participant_id).name
            for a in request.accounts
            if isinstance(a.target, OpenRouterTarget)
        }
        maxima = measure_run(measured, openrouter=routes)
    reservations, budget_warnings = _budget_warnings(request, maxima)
    warnings.extend(budget_warnings)
    return CapacityReport(
        declared=declared,
        bounds=bounds,
        measured=maxima,
        evidence_capacity_bytes=capacity,
        request_reservations=reservations,
        request_timeout_seconds=request.request_timeouts,
        warnings=tuple(warnings),
    )
