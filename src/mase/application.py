"""Check the inputs, run the experiment and verify the saved results."""

import asyncio
import hashlib
import os
import tempfile
from collections import Counter
from collections.abc import AsyncGenerator, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import (
    AbstractAsyncContextManager,
    AsyncExitStack,
    ExitStack,
    asynccontextmanager,
)
from dataclasses import dataclass, field, replace
from pathlib import Path
from time import monotonic
from typing import Literal

from mase import decisions
from mase.agents.controlled import ControlledTextPolicy
from mase.agents.controlled_protocol import RenderPlan
from mase.agents.definitions import ControlledTextPolicyDefinition, LivePolicyDefinition
from mase.agents.live import LivePolicy
from mase.agents.pacing import RateController, RequestTooLarge, combined, shared_pacer
from mase.agents.steps import ModelTransport
from mase.analysis.io import stream_table, write_tables
from mase.analysis.reports import ReportWriter
from mase.analysis.rows import ActionRow, DispatchRow, DueRow, RunTables, TurnRow
from mase.analysis.tables import build_tables, export_tables
from mase.async_runner import MixedPolicy, ModelPolicy, run_async, timed
from mase.authoring import ParticipantPolicy
from mase.checkpoint_types import (
    ResumeUnavailable,
    UncertainDispatch,
    callback_state,
)
from mase.checkpoints import RunnerLease
from mase.completion import CompletionPolicy
from mase.encoding import JsonValue, canonical_bytes, parse_json
from mase.engine import Engine, check_custom_actions
from mase.evidence import VerifiedWorld, verify_world
from mase.evidence_types import InvalidEvidence
from mase.input_errors import InputError, InputReason, OutputDirectoryExists
from mase.lifecycle import FAILING_STOPS, StopReason
from mase.openrouter_protocol import BOUND_BASE_TOKENS
from mase.project_revision import ProjectRevision, project_revision
from mase.provider import ProviderJournal
from mase.provider_errors import ProviderAccountUnavailable
from mase.provider_schemas import DispatchRecord, ProviderAccount, usage_contribution
from mase.request_pool import RequestPool, StudyRequests
from mase.resuming import ResumeSession
from mase.retention import delete_verified_state
from mase.run_artifacts import (
    RunArtifacts,
    read_private,
    replace_private,
    write_private,
)
from mase.run_checksums import write_checksums
from mase.run_costs import cost_text, response_sources, saved_costs
from mase.run_layout import RunLayout, RunPath
from mase.run_manifest import (
    MAX_RUN_MANIFEST_BYTES,
    ProjectIdentity,
    RunIdentity,
    RunManifest,
    SourceReference,
    declared_inputs,
    installed_platform,
    utc_now,
)
from mase.run_outcomes import RunStatus
from mase.run_settings import (
    DEFAULT_KEEP_STATE,
    DEFAULT_RESUMABLE,
    DEFAULT_TRANSCRIPTS,
    RunSettings,
)
from mase.runner import reset_targets
from mase.schema_types import ParticipantId, decode_wire_model
from mase.schemas import ExecutionSpec, ParticipantMode, spec_warnings
from mase.scoring import (
    MAX_SCORE_BYTES,
    ScoreReport,
    ScorerIdentity,
    validate_score_report,
)
from mase.source_archive import (
    SourceRoot,
    SourceRootIdentity,
    measure_source_root,
    read_source_root,
    retain_sources,
    verify_sources,
)
from mase.state_serialization import read_metadata
from mase.storage import Store, StoreUnavailable, resolve_evidence_capacity
from mase.verify.accounting import VerifiedAccounting, verify_logs
from mase.view.model import View
from mase.view.tools import check_custom_schemas
from mase.world.actions import CustomAction, custom_bindings


class ProviderRunFailed(RuntimeError):
    """Report that model turns stopped the run early; the stop reason names why."""


type ScorerCallback = Callable[
    [VerifiedWorld, VerifiedAccounting | None, RunTables], ScoreReport
]
type TransportFactory = Callable[[], AbstractAsyncContextManager[ModelTransport]]


@dataclass(frozen=True, slots=True)
class ControlledParticipant:
    definition: ControlledTextPolicyDefinition
    controller: Callable[[View], RenderPlan]


@dataclass(frozen=True, slots=True)
class RunRequest:
    spec: ExecutionSpec
    project_id: str
    project_version: str
    project_path: Path
    project_source_digest: str
    platform_source_digest: str
    project_manifest: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])
    custom_actions: tuple[CustomAction, ...] = ()
    scripted_policies: Mapping[ParticipantId, ParticipantPolicy] = field(
        default_factory=dict[ParticipantId, ParticipantPolicy]
    )
    live_definitions: tuple[LivePolicyDefinition, ...] = ()
    controlled_participants: tuple[ControlledParticipant, ...] = ()
    setup: Callable[[Engine], None] | None = None
    completion: CompletionPolicy | None = None
    scorer: ScorerCallback | None = None
    scorer_identity: ScorerIdentity | None = None
    settings: RunSettings = field(default_factory=RunSettings)
    resumable: bool = DEFAULT_RESUMABLE
    keep_state: bool = DEFAULT_KEEP_STATE
    # Write participant transcripts at the end of the run. The logs keep every
    # byte, so `mase transcripts` can write them later.
    transcripts: bool = DEFAULT_TRANSCRIPTS
    lockfiles: tuple[tuple[str, Path], ...] = ()
    study: str | None = None
    condition: str | None = None
    replicate: str | None = None
    attempt: int | None = None
    shared_sources: bool = False
    project_data: tuple[str, ...] = ()
    project_exclude: tuple[str, ...] = ()
    project_revision: ProjectRevision | None = None
    study_requests: StudyRequests | None = field(
        default=None, repr=False, compare=False
    )
    request_pools: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])
    on_start: Callable[[], None] | None = field(default=None, repr=False, compare=False)

    @property
    def accounts(self) -> tuple[ProviderAccount, ...]:
        """Return the model accounts, including those that write controlled messages."""
        return (
            *(definition.account for definition in self.live_definitions),
            *(item.definition.account for item in self.controlled_participants),
        )

    @property
    def request_timeouts(self) -> dict[str, float]:
        """Return the largest time available for a request before the run starts."""
        return {
            self.spec.participant(item.participant_id).name: min(
                self.spec.limits.wall_limit_seconds,
                self.settings.turn_timeout_seconds,
                item.target.timeout_seconds,
            )
            for item in self.accounts
        }

    def limit_errors(self) -> list[str]:
        """Find limits that cannot cover a single response."""
        errors: list[str] = []
        payers = {payer.payer_id: payer for payer in self.spec.provider_payers}
        rate = self.settings.rate_limit
        for account in self.accounts:
            participant = self.spec.participant(account.participant_id).name
            output = account.target.max_output_tokens
            payer = (
                payers.get(account.payer_id) if account.payer_id is not None else None
            )
            if account.budget.max_output_tokens < output:
                errors.append(
                    f"{participant} can request {output} output tokens, but the participant budget allows {account.budget.max_output_tokens}."
                )
            if payer and payer.max_output_tokens < output:
                errors.append(
                    f"{participant} needs {output} output tokens per request. The shared budget allows {payer.max_output_tokens}."
                )
            if (
                rate
                and rate.tokens_per_minute is not None
                and rate.tokens_per_minute
                <= output
                + (BOUND_BASE_TOKENS if account.target.provider == "openrouter" else 0)
            ):
                errors.append(
                    f"{participant} needs {output} output tokens plus input. The rate permits {rate.tokens_per_minute} tokens per minute."
                )
        return errors

    @property
    def project_root(self) -> SourceRoot:
        """Return the project source root with its data and exclude paths."""
        return SourceRoot(
            "project",
            "project",
            self.project_path,
            self.project_data,
            self.project_exclude,
        )


@dataclass(frozen=True, slots=True)
class RunResult:
    directory: Path
    status: RunStatus
    condition: str | None = None
    replicate: str | None = None

    @property
    def failed(self) -> bool:
        return self.status.failed


def prepare_run_request(
    spec: ExecutionSpec,
    *,
    project_path: Path,
    project_id: str,
    project_version: str,
    project_manifest: dict[str, JsonValue] | None = None,
    custom_actions: tuple[CustomAction, ...] = (),
    scripted_policies: Mapping[ParticipantId, ParticipantPolicy] | None = None,
    live_definitions: tuple[LivePolicyDefinition, ...] = (),
    controlled_participants: tuple[ControlledParticipant, ...] = (),
    setup: Callable[[Engine], None] | None = None,
    completion: CompletionPolicy | None = None,
    scorer: ScorerCallback | None = None,
    scorer_identity: ScorerIdentity | None = None,
    settings: RunSettings | None = None,
    resumable: bool = DEFAULT_RESUMABLE,
    keep_state: bool = DEFAULT_KEEP_STATE,
    transcripts: bool = DEFAULT_TRANSCRIPTS,
    lockfiles: tuple[tuple[str, Path], ...] = (),
    project_data: tuple[str, ...] = (),
    project_exclude: tuple[str, ...] = (),
) -> RunRequest:
    """Measure project and platform code and bind the declared callbacks."""
    source, files = read_source_root(
        SourceRoot("project", "project", project_path, project_data, project_exclude)
    )
    revision = project_revision(project_path, files)
    request = RunRequest(
        spec=spec,
        project_id=project_id,
        project_version=project_version,
        project_path=project_path,
        project_source_digest=source.digest,
        platform_source_digest=installed_platform().package_digest,
        project_manifest=project_manifest if project_manifest is not None else {},
        custom_actions=custom_actions,
        scripted_policies=dict(scripted_policies)
        if scripted_policies is not None
        else {},
        live_definitions=live_definitions,
        controlled_participants=controlled_participants,
        setup=setup,
        completion=completion,
        scorer=scorer,
        scorer_identity=scorer_identity,
        settings=settings if settings is not None else RunSettings(),
        resumable=resumable,
        keep_state=keep_state,
        transcripts=transcripts,
        lockfiles=lockfiles,
        project_data=tuple(project_data),
        project_exclude=tuple(project_exclude),
        project_revision=revision,
    )
    _validate_request(request, source)
    return request


def _validate_request(
    request: RunRequest, source: SourceRootIdentity | None = None
) -> SourceRootIdentity:
    spec = ExecutionSpec.model_validate(request.spec)
    ProjectIdentity(
        id=request.project_id,
        version=request.project_version,
        manifest=request.project_manifest,
        data=request.project_data,
        exclude=request.project_exclude,
        git=request.project_revision,
    )
    RunSettings.model_validate(request.settings)
    for flag in (
        request.resumable,
        request.keep_state,
        request.transcripts,
        request.shared_sources,
    ):
        if type(flag) is not bool:
            raise ValueError("Run options must use boolean values")
    if (request.scorer is None) != (request.scorer_identity is None):
        raise ValueError("A scorer and its identity must be supplied together")
    if (request.completion is None) != (spec.completion_policy_digest is None):
        raise ValueError("Completion configuration differs from the specification")
    if (
        request.completion is not None
        and request.completion.policy_digest != spec.completion_policy_digest
    ):
        raise ValueError("Completion digest differs from the specification")
    for callback in (request.setup, request.scorer):
        if callback is not None and not callable(callback):
            raise ValueError("Run callbacks must be callable")
    for participant in request.controlled_participants:
        if not callable(participant.controller):
            raise ValueError("Controlled participants require a callable controller")
    if request.completion is not None and not callable(
        getattr(request.completion, "evaluate", None)
    ):
        raise ValueError("Completion requires an evaluate method")
    if request.scorer_identity is not None:
        ScorerIdentity.model_validate(request.scorer_identity)
    for definition in request.live_definitions:
        LivePolicyDefinition.model_validate(definition)
    for controlled in request.controlled_participants:
        ControlledTextPolicyDefinition.model_validate(controlled.definition)
    custom_bindings(request.custom_actions)
    check_custom_actions(spec, request.custom_actions)
    check_custom_schemas(request.custom_actions)
    bindings: dict[ParticipantId, tuple[ParticipantMode, str | None]] = {}
    for participant, policy in request.scripted_policies.items():
        if not callable(getattr(policy, "decide", None)):
            raise ValueError("A scripted policy must implement decide")
        bindings[participant] = (
            ParticipantMode.SCRIPTED,
            getattr(policy, "policy_digest", None),
        )
        if request.resumable:
            callback_state(policy, required=True)
    for definition in (
        *request.live_definitions,
        *(item.definition for item in request.controlled_participants),
    ):
        participant = definition.account.participant_id
        if (
            participant in bindings
            or definition.account.budget.execution_id != spec.execution_id
        ):
            raise ValueError("Provider bindings repeat or name another execution")
        declaration = definition.participant(spec.participant(participant).name)
        declared = spec.participant(participant)
        if (
            declared.policy_id != declaration.policy_id
            or declared.policy_version != declaration.policy_version
        ):
            raise ValueError("Provider policy identity differs from its declaration")
        bindings[participant] = (declaration.mode, definition.policy_digest)
    if set(bindings) != {item.participant_id for item in spec.participants}:
        raise ValueError("Bind exactly one policy to every participant")
    resets = reset_targets(spec)
    for participant in spec.participants:
        mode, identity = bindings[participant.participant_id]
        if participant.mode != mode and not (
            participant.mode is ParticipantMode.RECORDED
            and mode is ParticipantMode.SCRIPTED
        ):
            raise ValueError("Participant mode differs from its policy")
        if (
            participant.policy_digest is not None
            and participant.policy_digest != identity
        ):
            raise ValueError("Policy digest differs from the declaration")
        if participant.participant_id in resets:
            policy = request.scripted_policies.get(participant.participant_id)
            if policy is not None and not callable(
                getattr(policy, "reset_context", None)
            ):
                raise ValueError(
                    f"{participant.name} receives a context reset, so its policy "
                    "needs reset_context(); wrap a policy without memory in "
                    "StatelessPolicy"
                )
    if request.resumable:
        for controlled in request.controlled_participants:
            callback_state(controlled.controller, required=True)
        if request.completion is not None:
            callback_state(request.completion, required=True)
    if source is None:
        source = measure_source_root(request.project_root)
    if (
        source.digest != request.project_source_digest
        or installed_platform().package_digest != request.platform_source_digest
    ):
        raise ValueError("Source changed after the request was prepared")
    return source


def _manifest(
    request: RunRequest, source: SourceRootIdentity, evidence_capacity: int
) -> RunManifest:
    agents: list[dict[str, JsonValue]] = []
    for definition in request.live_definitions:
        agents.append(
            {"kind": "live", "definition": definition.model_dump(mode="json")}
        )
    for participant in request.controlled_participants:
        agents.append(
            {
                "kind": "controlled",
                "definition": participant.definition.model_dump(mode="json"),
            }
        )
    spec, schedule = declared_inputs(request.spec)
    locks: dict[str, str] = {}
    for name, path in request.lockfiles:
        if name in locks:
            raise ValueError("Lockfile names must be unique")
        locks[name] = hashlib.sha256(
            read_private(path, limit=16 * 1024 * 1024)
        ).hexdigest()
    return RunManifest(
        run=RunIdentity(
            execution_id=request.spec.execution_id,
            created_at=utc_now(),
            study=request.study,
            condition=request.condition,
            replicate=request.replicate,
            seed=request.spec.effective_seed,
            attempt=request.attempt,
        ),
        project=ProjectIdentity(
            id=request.project_id,
            version=request.project_version,
            manifest=request.project_manifest,
            data=request.project_data,
            exclude=request.project_exclude,
            git=request.project_revision,
        ),
        spec=spec,
        schedule=schedule,
        resolved={
            "evidence_capacity_bytes": evidence_capacity,
            **(
                {"request_pools": request.request_pools}
                if request.request_pools
                else {}
            ),
            "warnings": list(spec_warnings(request.spec)),
            **(
                {"request_timeout_seconds": dict(request.request_timeouts)}
                if request.accounts
                else {}
            ),
            "groups": {
                name: [
                    str(item) for item in request.spec.participant_index().resolve(refs)
                ]
                for name, refs in request.spec.groups.items()
            },
        },
        agents=tuple(agents),
        platform=installed_platform(),
        sources=SourceReference(
            scope="study" if request.shared_sources else "run", root=source
        ),
        settings=request.settings,
        keep_state=request.keep_state,
        transcripts=request.transcripts,
        resumable=request.resumable,
        scorer=None
        if request.scorer_identity is None
        else request.scorer_identity.model_dump(mode="json"),
        actions=custom_bindings(request.custom_actions),
        lockfiles=locks,
    )


def design_manifest(request: RunRequest) -> RunManifest:
    """Return the run manifest that a request declares, before the run starts.

    It measures the project sources. Its evidence capacity is a placeholder,
    so use it for `design_digest`, not as the run's retained manifest.
    """
    return _manifest(request, _validate_request(request), 0)


@asynccontextmanager
async def open_transports(
    request: RunRequest,
    transport: ModelTransport | None,
    transports: Mapping[str, ModelTransport] | None,
    factories: Mapping[str, TransportFactory] | None,
    allow_network: bool,
) -> AsyncGenerator[dict[str, ModelTransport]]:
    """Open owned clients before reading limits or saving a manifest."""
    if factories is not None and (transport is not None or transports is not None):
        raise ValueError("Select borrowed transports or transport factories")
    async with AsyncExitStack() as stack:
        if factories is not None:
            _validate_request(request)
            if not allow_network and any(
                a.source == "network" for a in request.accounts
            ):
                raise ValueError("Network execution requires explicit authorization")
            transports = {
                name: await stack.enter_async_context(factory())
                for name, factory in factories.items()
            }
        yield transport_map(request, transport, transports, allow_network)


def bind_request_limits(
    request: RunRequest, clients: Mapping[str, ModelTransport]
) -> RunRequest:
    """Use one set of client limits for admission, recording and recovery."""
    errors = request.limit_errors()
    if errors:
        raise ValueError(" ".join(errors))
    limits: dict[str, JsonValue] = {}
    for provider, client in clients.items():
        pool = getattr(client, "request_pool", None)
        if isinstance(pool, RequestPool):
            limits[provider] = dict(pool.limits)
    return (
        replace(request, request_pools=limits)
        if limits != request.request_pools
        else request
    )


def transport_map(
    request: RunRequest,
    transport: ModelTransport | None,
    transports: Mapping[str, ModelTransport] | None,
    allow_network: bool,
    *,
    study: bool = False,
) -> dict[str, ModelTransport]:
    accounts = request.accounts
    providers = {account.target.provider for account in accounts}
    if transport is not None and transports is not None:
        raise ValueError("Select one transport binding method")
    if study and not providers:
        return {}
    if transport is not None:
        if len(providers) != 1:
            raise ValueError("A single transport requires one provider")
        result = {next(iter(providers)): transport}
    else:
        result = {
            k: v for k, v in (transports or {}).items() if not study or k in providers
        }
    if providers != set(result):
        raise ValueError("Bind one transport to every configured provider")
    for account in accounts:
        client = result[account.target.provider]
        if (
            getattr(client, "provider", account.target.provider)
            != account.target.provider
            or client.source != account.source
        ):
            raise ValueError("Transport differs from the provider configuration")
        if account.source == "network" and not allow_network:
            raise ValueError("Network execution requires explicit authorization")
        if (
            study
            and client.source == "network"
            and request.settings.max_concurrent_requests is None
            and not isinstance(getattr(client, "request_pool", None), RequestPool)
        ):
            raise ValueError(
                "Set a request limit on the provider pool or in RunSettings."
            )
    return result


def _policies(
    request: RunRequest,
    engine: Engine,
    journal: ProviderJournal,
    transports: Mapping[str, ModelTransport],
) -> dict[ParticipantId, MixedPolicy]:
    result: dict[ParticipantId, MixedPolicy] = dict(request.scripted_policies)
    for definition in request.live_definitions:
        result[definition.account.participant_id] = LivePolicy(
            engine, journal, definition, transports[definition.account.target.provider]
        )
    for item in request.controlled_participants:
        result[item.definition.account.participant_id] = ControlledTextPolicy(
            engine,
            journal,
            item.definition,
            item.controller,
            transports[item.definition.account.target.provider],
        )
    return result


def _counts(store: Store, artifacts: RunArtifacts) -> None:
    with store.transaction() as connection:
        artifacts.decisions = {
            str(row[0]): int(row[1])
            for row in connection.execute(
                "SELECT status,count(*) FROM decisions GROUP BY status"
            )
        }
        round_number = read_metadata(connection, "round")
        order = read_metadata(connection, "round_order")
        started = connection.execute(
            "SELECT 1 FROM events WHERE kind='round.started' LIMIT 1"
        ).fetchone()
        artifacts.rounds_completed = (
            int(round_number) if type(round_number) is int and started else 0
        )
        if started and type(round_number) is int and isinstance(order, list):
            try:
                decisions.require_settled(connection, round_number, len(order))
            except decisions.DecisionUnavailable:
                pass
            else:
                artifacts.rounds_completed += 1
        costs = connection.execute(
            "SELECT COALESCE(sum(cost_nanodollars),0) FROM provider_usage"
        ).fetchone()
        artifacts.cost_nanodollars = int(costs[0])
        # The cost includes the reservations of unresolved requests; report
        # them apart, as the verified accounting does at the end of a run.
        held = [
            DispatchRecord.model_validate_json(item[0])
            for item in connection.execute(
                "SELECT record FROM provider_dispatches WHERE unresolved = 1"
            )
        ]
        artifacts.unresolved_accounting = len(held)
        artifacts.unresolved_cost_nanodollars = sum(
            usage_contribution(record)[3] for record in held
        )
        row = connection.execute(
            "SELECT payload FROM events WHERE kind='execution.stopped' ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        if row is not None:
            value = parse_json(row[0])
            if isinstance(value, dict):
                artifacts.stop_reason = str(value["reason"])


def _export(
    request: RunRequest,
    layout: RunLayout,
    engine: Engine,
    journal: ProviderJournal,
    artifacts: RunArtifacts,
) -> tuple[str, str | None]:
    """Verify staged logs before publishing them and deriving reports.

    Return the verified world digest and accounting digest.
    """
    staging = layout.state / "exports"
    staging.mkdir(mode=0o700, exist_ok=True)
    staged_world = staging / "world.jsonl"
    replace_private(staged_world, engine.export_world)
    # The replay that verifies the world log also derives the views that the
    # transcripts show, so the reports need no second replay.
    reports = ReportWriter(layout.root, transcripts=request.transcripts)
    try:
        return _verify_and_publish(
            request, layout, journal, artifacts, staged_world, reports
        )
    finally:
        reports.discard()


def _verify_and_publish(
    request: RunRequest,
    layout: RunLayout,
    journal: ProviderJournal,
    artifacts: RunArtifacts,
    staged_world: Path,
    reports: ReportWriter,
) -> tuple[str, str | None]:
    staging = staged_world.parent
    timings = artifacts.timings
    staged_accounting: Path | None = None
    if artifacts.accounting_required:
        artifacts.current_stage = "accounting_export"
        staged_accounting = staging / "accounting.jsonl"
        replace_private(staged_accounting, journal.export_accounting)
    artifacts.current_stage = "world_verify"
    with timed(timings, "verification"):
        try:
            verified_world, accounting = verify_logs(
                staged_world, staged_accounting, observe=reports.observe
            )
        except InvalidEvidence:
            if staged_accounting is not None and _world_is_valid(staged_world):
                artifacts.current_stage = "accounting_verify"
            raise
    artifacts.current_stage = "world_export"
    layout.world.parent.mkdir(mode=0o700, exist_ok=True)
    write_private(layout.world, verified_world.write_to)
    if accounting is not None:
        artifacts.current_stage = "accounting_export"
        write_private(layout.accounting, accounting.write_to)
    # The published logs are copies of the verified staged logs. Equal
    # digests bind them to that verification without another replay.
    world = verified_world.moved(layout.world)
    artifacts.world_evidence = "verified"
    if accounting is not None:
        accounting = accounting.moved(layout.accounting)
        artifacts.accounting_evidence = "verified"
        artifacts.cost_nanodollars = accounting.cost_nanodollars
        artifacts.unresolved_accounting = accounting.unresolved
        artifacts.unresolved_cost_nanodollars = accounting.unresolved_cost_nanodollars
    artifacts.current_stage = "analysis"
    scored = request.scorer is not None and request.scorer_identity is not None
    # A scorer reads the rows in memory; otherwise they go to the files as
    # the verified events produce them.
    with timed(timings, "tables"):
        tables = build_tables(world, accounting) if scored else None
        if tables is None:
            export_tables(world, accounting, layout.tables)
        else:
            write_tables(tables, layout.tables)
    with timed(timings, "transcripts"):
        reports.publish(world, accounting)
    if request.scorer is not None and request.scorer_identity is not None:
        assert tables is not None
        artifacts.current_stage = "score"
        with timed(timings, "score"):
            proposed = request.scorer(world, accounting, tables)
        score = validate_score_report(
            world,
            request.scorer_identity,
            proposed,
            accounting_digest=None if accounting is None else accounting.digest,
        )
        layout.score.parent.mkdir(mode=0o700, exist_ok=True)
        write_private(layout.score, canonical_bytes(score.model_dump(mode="json")))
    artifacts.analysis = "completed"
    return world.world_digest, None if accounting is None else accounting.digest


def _world_is_valid(path: Path) -> bool:
    """Return whether the world log alone verifies, to name a failed log."""
    try:
        verify_world(path)
    except InvalidEvidence:
        return False
    return True


def _record_export_failure(artifacts: RunArtifacts, error: Exception) -> None:
    if artifacts.current_stage in {"analysis", "score"}:
        artifacts.analysis = "failed"
    elif artifacts.current_stage == "world_verify":
        artifacts.world_evidence = "invalid"
    elif artifacts.current_stage == "accounting_verify":
        artifacts.accounting_evidence = "invalid"
    artifacts.record(error, artifacts.current_stage)


# A run README lists each participant up to this count, then counts by mode.
_LISTED_PARTICIPANTS = 12


def _counted(counts: Counter[str]) -> str:
    return ", ".join(f"{key} {value}" for key, value in sorted(counts.items()))


def _table_summary(layout: RunLayout) -> tuple[str, str]:
    """Read each analysis table once using the same bounds as the analysis API."""
    import html

    if not (layout.tables / "manifest.json").is_file():
        return "", ""
    refused: Counter[str] = Counter()
    denied: Counter[str] = Counter()
    for action in stream_table(layout.tables, "actions"):
        assert isinstance(action, ActionRow)
        if action.outcome == "refused":
            refused[action.reason or ""] += 1
        elif action.outcome != "committed":
            denied[action.reason or action.outcome] += 1
    endings: Counter[str] = Counter()
    for turn in stream_table(layout.tables, "turns"):
        assert isinstance(turn, TurnRow)
        if turn.status != "completed":
            endings[f"{turn.status} ({turn.ended or ''})"] += 1
        elif turn.ended:
            endings[turn.ended] += 1
    missed = sum(
        isinstance(row, DueRow) and row.status == "missed"
        for row in stream_table(layout.tables, "due")
    )
    resent = total = read_input = read = write_input = written = unreported = 0
    for request in stream_table(layout.tables, "dispatches"):
        assert isinstance(request, DispatchRow)
        resent += int(request.attempt > 0)
        if request.state != "completed" or request.input_tokens is None:
            continue
        tokens = request.input_tokens
        total += tokens
        if request.cache_read_tokens is not None:
            read_input += tokens
            read += request.cache_read_tokens
        if request.cache_write_tokens is not None:
            write_input += tokens
            written += request.cache_write_tokens
        if request.cache_read_tokens is None and request.cache_write_tokens is None:
            unreported += 1
    lines: list[str] = []
    if endings:
        lines.append(f"Model turn endings: {html.escape(_counted(endings))}.")
    lines.append(
        "Calls refused in the turn: "
        + (html.escape(_counted(refused)) if refused else "none")
        + ". Actions that the world refused: "
        + (html.escape(_counted(denied)) if denied else "none")
        + "."
    )
    if resent:
        lines.append(f"Provider requests sent again: {resent}.")
    if missed:
        lines.append(f"MASE recorded {missed} missed writes. See `tables/due.csv`.")
    summary = "\n\n".join(lines) + "\n\n"
    if not read_input and not write_input:
        return (
            summary,
            f"The provider did not report cache counts for {unreported} completed requests.\n\n"
            if unreported
            else "",
        )
    lines = [f"Input tokens of completed requests: {total:,}."]
    for label, part, basis, kind in (
        ("Read from", read, read_input, "reads"),
        ("Written to", written, write_input, "writes"),
    ):
        if not basis:
            lines.append(f"The provider did not report cache {kind}.")
            continue
        share = f"{label} the provider cache: {100 * part / basis:.0f}%"
        lines.append(
            f"{share}."
            if basis == total
            else f"{share} of the input of the requests that report cache {kind}."
        )
    return summary, " ".join(lines) + "\n\n"


def _run_readme(layout: RunLayout, status: RunStatus, manifest: RunManifest) -> None:
    import html

    turn_summary, cache_summary = _table_summary(layout)
    sources = response_sources(list(manifest.agents))
    costs = saved_costs(layout.root, status, sources)
    source_labels = {
        "fixture": "offline simulation",
        "network": "provider",
        "manual": "manual",
    }
    roles = {
        str(item.participant_id): (
            "model" if item.mode.value == "live" else item.mode.value
        )
        + (
            f" ({source_labels.get(sources[str(item.participant_id)], 'source unknown')})"
            if str(item.participant_id) in sources
            else ""
        )
        for item in manifest.spec.participants
    }
    if len(manifest.spec.participants) <= _LISTED_PARTICIPANTS:
        participants = "\n".join(
            f"- {html.escape(item.name)}: {roles[str(item.participant_id)]}."
            for item in manifest.spec.participants
        )
    else:
        modes = Counter(roles.values())
        participants = (
            f"Participants: {len(manifest.spec.participants)} "
            f"({html.escape(_counted(modes))}); `tables/participants.csv` "
            "lists them."
        )
    models: set[str] = set()
    for agent in manifest.agents:
        definition = agent.get("definition")
        account = definition.get("account") if isinstance(definition, dict) else None
        target = account.get("target") if isinstance(account, dict) else None
        if isinstance(target, dict) and isinstance(target.get("model"), str):
            models.add(str(target["model"]))
    score_text = "Score: unavailable."
    if status.analysis == "completed" and layout.score.is_file():
        score = decode_wire_model(
            ScoreReport,
            read_private(layout.score, limit=MAX_SCORE_BYTES),
            max_bytes=MAX_SCORE_BYTES,
        )
        score_text = f"The project scorer marked the run `{score.validity.value}`. Useful completion: {score.useful_completion}."
    elif manifest.scorer is None:
        score_text = "No project scorer was supplied."
    assignment = (
        f"Study: {html.escape(manifest.run.study or 'standalone')}. "
        f"Condition: {html.escape(manifest.run.condition or 'none')}. "
        f"Replicate: {html.escape(manifest.run.replicate or 'none')}."
        + ("" if manifest.run.attempt is None else f" Attempt: {manifest.run.attempt}.")
        + "\n\n"
    )
    decisions_text = (
        ", ".join(f"{key}: {value}" for key, value in sorted(status.decisions.items()))
        or "none"
    )
    text = (
        "# Run\n\n"
        + assignment
        + participants
        + "\n\n"
        + "Models: "
        + html.escape(", ".join(sorted(models)) or "none")
        + ".\n\n"
        + score_text
        + "\n\n"
        + f"Decisions by status ({decisions_text}).\n\n"
        + turn_summary
        + f"Execution ID: {manifest.run.execution_id}.\n\n"
        f"Execution: {status.execution}. Completed rounds: {status.rounds_completed}.\n\n"
        f"Stop reason: {status.stop_reason or 'not stopped'}. Analysis: {status.analysis}.\n\n"
        + cost_text(costs)
        + (
            f" Simulated reservations still open: {status.unresolved_accounting} (USD {status.unresolved_cost_nanodollars / 1e9:.9f})."
            if costs.response_source == "fixture" and status.unresolved_accounting
            else ""
        )
        + "\n\n"
        + cache_summary
        + "See `run.json` for the settings and source files. `status.json` records outcomes. "
        "Check `evidence/` for the logs and `tables/` for the results. "
        "If available, read `transcripts/` for participant transcripts and `results/score.json` for the score.\n\n"
        "Run `mase verify-run` with this folder to check the saved files. "
        "The `.state/` directory, when present, holds working state for recovery or accounting.\n"
    )
    replace_private(layout.root / "README.md", text.encode())


def _create_run(layout: RunLayout, request: RunRequest, manifest: RunManifest) -> None:
    """Publish the sources, manifest and state directory in one rename."""
    destination = layout.root
    if destination.exists() or destination.is_symlink():
        raise OutputDirectoryExists()
    # Keep incomplete inputs outside the execution directory. No engine or
    # transport can use them before the rename succeeds.
    with tempfile.TemporaryDirectory(
        dir=destination.parent, prefix=f".mase-setup-{manifest.run.execution_id}-"
    ) as folder:
        staging = RunLayout(Path(folder))
        retained = retain_sources(
            request.project_root, manifest.source_directory(staging.root)
        )
        if retained != manifest.sources.root:
            raise ValueError("Project source changed during retention")
        write_private(staging.inputs, canonical_bytes(manifest.model_dump(mode="json")))
        staging.state.mkdir(mode=0o700)
        if destination.exists() or destination.is_symlink():
            raise OutputDirectoryExists()
        staging.root.rename(destination)
        descriptor = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


async def finish_work[T](
    executor: ThreadPoolExecutor | None, callback: Callable[[], T]
) -> T:
    """Keep the database open and the run locked until the worker thread finishes."""
    if executor is None:
        return callback()
    pending = asyncio.get_running_loop().run_in_executor(executor, callback)
    cancellation = None
    while not pending.done():
        try:
            await asyncio.shield(pending)
        except asyncio.CancelledError as exc:
            cancellation = exc
    result = pending.result()
    if cancellation is not None:
        raise cancellation
    return result


@dataclass(frozen=True, slots=True)
class PreparedRun:
    """Keep the request, provider clients and checked inputs together until execution."""

    request: RunRequest
    clients: dict[str, ModelTransport]
    manifest: RunManifest

    def pace(
        self, stack: ExitStack, controllers: dict[int, RateController] | None = None
    ) -> dict[int, RateController]:
        """Keep one rate controller per client for the whole session."""
        if controllers is None:
            controllers = {}
        settings = self.request.settings
        for client in self.clients.values():
            if id(client) not in controllers:
                controllers[id(client)] = stack.enter_context(
                    shared_pacer(
                        client, settings.max_concurrent_requests, settings.rate_limit
                    )
                )
        return controllers


def prepare_execution(
    request: RunRequest,
    clients: dict[str, ModelTransport],
    source: SourceRootIdentity | None = None,
) -> PreparedRun:
    bound = bind_request_limits(request, clients)
    return PreparedRun(
        bound, clients, _manifest(bound, source or _validate_request(bound), 0)
    )


async def run_application_async(
    request: RunRequest,
    directory: RunPath,
    *,
    export_executor: ThreadPoolExecutor | None = None,
    transport: ModelTransport | None = None,
    transports: Mapping[str, ModelTransport] | None = None,
    transport_factories: Mapping[str, TransportFactory] | None = None,
    allow_network: bool = False,
    pause_after_round: int | None = None,
    pause_when: Callable[[int], bool] | None = None,
    resume: bool = False,
    unknown_on_resume: Literal["block", "skip"] = "block",
) -> RunResult:
    """Admit one local run, retain its evidence, and report each outcome.

    A resumable run can supply a synchronous operator check via `pause_when`.
    It receives each completed nonterminal round number and can request a
    checkpoint before the next round starts. Supply it again when resuming.

    An optional caller-owned thread pool moves export, scoring and closing
    off the event loop. Opt in only with thread-safe project scorers.
    """
    if pause_when is not None and (not request.resumable or not callable(pause_when)):
        raise ValueError("pause_when requires a callable and a resumable request")
    directory = Path(directory)
    source = _validate_request(request)
    _check_options(
        request,
        resume=resume,
        pause_after_round=pause_after_round,
        unknown_on_resume=unknown_on_resume,
        borrowed=transport is not None or transports is not None,
        factories=transport_factories is not None,
        allow_network=allow_network,
    )
    async with AsyncExitStack() as resources:
        clients = await resources.enter_async_context(
            open_transports(
                request, transport, transports, transport_factories, allow_network
            )
        )
        if resume and request.study_requests is None:
            from mase.run_provenance import read_manifest

            retained = read_manifest(directory)
            if retained.sources.scope == "study" and retained.run.attempt is not None:
                from mase.study import Study

                study = Study.read(directory.parents[3])
                batch = resources.enter_context(study.execution())
                request = replace(request, study_requests=batch)
        prepared = prepare_execution(request, clients, source)
        with ExitStack() as pacing:
            return await execute_prepared(
                prepared,
                directory,
                prepared.pace(pacing),
                export_executor=export_executor,
                pause_after_round=pause_after_round,
                pause_when=pause_when,
                resume=resume,
                unknown_on_resume=unknown_on_resume,
            )


async def execute_prepared(
    prepared: PreparedRun,
    directory: Path,
    controllers: dict[int, RateController],
    *,
    export_executor: ThreadPoolExecutor | None = None,
    pause_after_round: int | None = None,
    pause_when: Callable[[int], bool] | None = None,
    resume: bool = False,
    unknown_on_resume: Literal["block", "skip"] = "block",
) -> RunResult:
    """Run a validated assignment while the caller owns the provider clients."""
    request, clients, manifest = prepared.request, prepared.clients, prepared.manifest
    with ExitStack() as owner:
        layout = RunLayout(directory)
        if not resume and not directory.parent.is_dir():
            raise InputError(InputReason.OUTPUT_PARENT_MISSING)
        if resume or (request.on_start is not None and layout.inputs.is_file()):
            manifest, capacity = _retained_manifest(manifest, layout, resume=resume)
        else:
            capacity = resolve_evidence_capacity(
                request.spec.limits.max_evidence_bytes, directory.parent
            )
            manifest = manifest.model_copy(
                update={
                    "resolved": {
                        **manifest.resolved,
                        "evidence_capacity_bytes": capacity,
                    }
                }
            )
            RunManifest.model_validate(manifest)
            await asyncio.to_thread(_create_run, layout, request, manifest)
        manifest_digest = hashlib.sha256(
            canonical_bytes(manifest.model_dump(mode="json"))
        ).hexdigest()
        artifacts = RunArtifacts(
            directory, request.spec.execution_id, bool(request.accounts)
        )
        artifacts.started_at = manifest.run.created_at
        interruption: BaseException | None = None
        exported: tuple[str, str | None] | None = None
        session: ResumeSession | None = None
        resume_admitted = False
        # The runner lease lasts until the status exists: a study replaces an
        # attempt without a status only when no process holds its lease.
        try:
            async with AsyncExitStack() as stack:
                lease = owner.enter_context(RunnerLease(layout.state))
                # A crash can leave an empty database between setup and the start event.
                existing_setup = (
                    request.on_start is not None and layout.database.exists()
                )
                store = stack.enter_context(
                    Store(layout.database, create=not resume and not existing_setup)
                )
                if not resume and request.on_start is not None:
                    request.on_start()
                engine = (
                    Engine(store, request.custom_actions)
                    if resume
                    else Engine.initialize(
                        store,
                        request.spec,
                        actions=request.custom_actions,
                        evidence_capacity=capacity,
                    )
                )
                journal = ProviderJournal(store)
                if resume and engine.status.value != "running":
                    raise ResumeUnavailable("Only an unfinished execution can resume")
                epoch = lease.claim(store)
                engine.bind_run_manifest(manifest_digest)
                policies = _policies(request, engine, journal, clients)
                for policy in policies.values():
                    if isinstance(policy, ModelPolicy):
                        policy.settings.study_requests = request.study_requests
                        policy.settings.pacer = controllers[
                            id(policy.transport)
                        ].for_run()
                artifacts.current_stage = "setup"
                if not resume and request.setup is not None:
                    request.setup(engine)
                artifacts.current_stage = "execution"
                if request.resumable:
                    session = ResumeSession(
                        engine,
                        store,
                        policies,
                        journal=journal,
                        epoch=epoch,
                        manifest_digest=manifest_digest,
                        directory=layout.checkpoints,
                        completion=request.completion,
                    )
                    session.restore() if resume else session.initialize()
                resume_admitted = True
                execution_started = monotonic()
                try:
                    if session is not None:
                        result = await session.run(
                            resume=resume,
                            settings=request.settings,
                            pause_after_round=pause_after_round,
                            pause_when=pause_when,
                            unknown_on_resume=unknown_on_resume,
                            timings=artifacts.timings,
                        )
                    else:
                        result = await run_async(
                            engine,
                            policies,
                            journal=journal,
                            completion=request.completion,
                            settings=request.settings,
                            timings=artifacts.timings,
                        )
                    artifacts.execution = "paused" if result is None else "completed"
                except UncertainDispatch:
                    artifacts.execution = "blocked"
                    if session is not None:
                        session.checkpoint("blocked")
                except ProviderAccountUnavailable as exc:
                    # The round applied no actions; resume sends the refused
                    # requests again once the account has funds.
                    artifacts.record(exc, "execution")
                    if session is not None:
                        artifacts.execution = "suspended"
                        session.checkpoint("suspended")
                    else:
                        artifacts.execution = "failed"
                except (KeyboardInterrupt, asyncio.CancelledError) as exc:
                    interruption = exc
                    artifacts.execution = (
                        "suspended" if session is not None else "interrupted"
                    )
                    artifacts.record(exc, "execution")
                    if session is not None:
                        session.checkpoint("suspended")
                except Exception as exc:
                    artifacts.execution = "failed"
                    artifacts.record(exc, "execution")
                    engine.stop(StopReason.APPLICATION_FAILURE)
                _record_time(artifacts, session, request, execution_started)
                _counts(store, artifacts)
                pacers = {
                    id(policy.settings.pacer): policy.settings.pacer
                    for policy in policies.values()
                    if isinstance(policy, ModelPolicy)
                }
                if pacers:
                    artifacts.pacing = combined(
                        item.summary for item in pacers.values()
                    )
                if artifacts.execution == "completed" and any(
                    p.too_large for p in pacers.values()
                ):
                    if not any(
                        r.state.value
                        in {"completed", "dispatched", "unknown", "rejected"}
                        for r in journal.records()
                    ):
                        artifacts.execution = "failed"
                        artifacts.record(
                            RequestTooLarge("No model request fit the token rate."),
                            "execution",
                        )
                if artifacts.stop_reason in FAILING_STOPS:
                    artifacts.execution = "failed"
                    artifacts.record(ProviderRunFailed(), "execution")
                if artifacts.execution not in {"paused", "suspended", "blocked"}:
                    engine.freeze()
                    artifacts.current_stage = "world_export"
                    try:
                        exported = await finish_work(
                            export_executor,
                            lambda: _export(
                                request, layout, engine, journal, artifacts
                            ),
                        )
                    except Exception as exc:
                        _record_export_failure(artifacts, exc)
                artifacts.current_stage = "close"
        except (Exception, KeyboardInterrupt, asyncio.CancelledError) as exc:
            if resume and not resume_admitted:
                raise
            artifacts.execution = (
                "failed"
                if artifacts.execution == "not_started"
                else artifacts.execution
            )
            artifacts.record(exc, artifacts.current_stage)
            if isinstance(exc, (KeyboardInterrupt, asyncio.CancelledError)):
                interruption = exc
        status = await finish_work(
            export_executor,
            lambda: _close(request, layout, manifest, artifacts, exported, owner),
        )
    if interruption is not None:
        raise interruption
    return RunResult(directory, status, request.condition, request.replicate)


def _check_options(
    request: RunRequest,
    *,
    resume: bool,
    pause_after_round: int | None,
    unknown_on_resume: str,
    borrowed: bool,
    factories: bool,
    allow_network: bool,
) -> None:
    """Refuse run options that contradict each other or the request."""
    if unknown_on_resume not in {"block", "skip"}:
        raise ValueError("Unknown requests can be blocked or skipped")
    if (resume or pause_after_round is not None) and not request.resumable:
        raise ValueError("Pause and resume require a resumable request")
    if pause_after_round is not None and (
        type(pause_after_round) is not int
        or not 0 <= pause_after_round < request.spec.rounds
    ):
        raise ValueError("Pause round must be inside the declared horizon")
    if factories and borrowed:
        raise ValueError("Select borrowed transports or transport factories")
    definitions = (
        *request.live_definitions,
        *(item.definition for item in request.controlled_participants),
    )
    if (
        any(item.account.source == "network" for item in definitions)
        and not allow_network
    ):
        raise ValueError("Network execution requires explicit authorization")


def _retained_manifest(
    manifest: RunManifest, layout: RunLayout, *, resume: bool = True
) -> tuple[RunManifest, int]:
    """Return the manifest and capacity of a run that can resume with `request`."""
    retained = decode_wire_model(
        RunManifest,
        read_private(layout.inputs, limit=MAX_RUN_MANIFEST_BYTES),
        max_bytes=MAX_RUN_MANIFEST_BYTES,
    )
    # Free disk space changes; a resumed run keeps its first capacity.
    capacity = retained.resolved.get("evidence_capacity_bytes")
    if type(capacity) is not int:
        raise ResumeUnavailable(
            "Resume inputs or source bytes differ from the retained run"
        )
    comparable = manifest.model_copy(
        update={
            "run": retained.run,
            "resolved": {**manifest.resolved, "evidence_capacity_bytes": capacity},
        }
    )
    if (
        comparable != retained
        or verify_sources(retained.source_directory(layout.root))
        != manifest.sources.root
    ):
        raise ResumeUnavailable(
            "Resume inputs or source bytes differ from the retained run"
        )
    if not resume:
        if (
            layout.status.exists()
            or retained.run.execution_id != manifest.run.execution_id
        ):
            raise ResumeUnavailable(
                "Study setup conflicts with existing execution state"
            )
        return retained, capacity
    with Store(layout.database) as state, state.transaction() as connection:
        if read_metadata(connection, "status") != "running":
            raise ResumeUnavailable("Only an unfinished execution can resume")
    return retained, capacity


def _record_time(
    artifacts: RunArtifacts,
    session: ResumeSession | None,
    request: RunRequest,
    started: float,
) -> None:
    """Record the elapsed time and, for a resumable run, the time remaining."""
    if session is None:
        artifacts.elapsed_seconds = max(0.0, monotonic() - started)
        return
    remaining = (
        session.remaining
        if artifacts.execution in {"paused", "suspended", "blocked"}
        else session.deadline - session.clock()
    )
    artifacts.remaining_seconds = max(0.0, remaining)
    artifacts.elapsed_seconds = max(
        0.0, request.spec.limits.wall_limit_seconds - remaining
    )


def _close(
    request: RunRequest,
    layout: RunLayout,
    manifest: RunManifest,
    artifacts: RunArtifacts,
    exported: tuple[str, str | None] | None,
    lease: ExitStack,
) -> RunStatus:
    """Save the status and checksums, then delete verified working state.

    `lease` holds the runner lease; it is released after the status exists.
    MASE deletes the state only after a verified, successful run without
    unresolved costs, unless the request keeps it.
    """
    status = artifacts.save_status()
    _run_readme(layout, status, manifest)
    write_checksums(layout.root)
    lease.close()
    if (
        exported is not None
        and not request.keep_state
        and not status.failed
        and status.execution == "completed"
        and status.unresolved_accounting == 0
    ):
        try:
            delete_verified_state(layout.root, *exported)
        except (ValueError, OSError, StoreUnavailable) as error:
            artifacts.record(error, "close")
            status = artifacts.save_status()
            _run_readme(layout, status, manifest)
            write_checksums(layout.root)
    return status


def run_scripted(request: RunRequest, directory: RunPath) -> RunResult:
    """Run a scripted application through the common execution owner."""
    if request.live_definitions or request.controlled_participants:
        raise ValueError("Use the asynchronous application for model participants")
    return asyncio.run(run_application_async(request, directory))


async def resume_application_async(
    request: RunRequest,
    directory: RunPath,
    *,
    transport: ModelTransport | None = None,
    transports: Mapping[str, ModelTransport] | None = None,
    transport_factories: Mapping[str, TransportFactory] | None = None,
    allow_network: bool = False,
    pause_after_round: int | None = None,
    unknown_on_resume: Literal["block", "skip"] = "block",
) -> RunResult:
    """Resume from retained input and checkpoint identities."""
    return await run_application_async(
        request,
        directory,
        transport=transport,
        transports=transports,
        transport_factories=transport_factories,
        allow_network=allow_network,
        pause_after_round=pause_after_round,
        resume=True,
        unknown_on_resume=unknown_on_resume,
    )
