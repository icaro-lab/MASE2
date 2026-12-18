"""Declare each participant once and build the spec and run request together.

The spec stays pure data that the evidence records. This module only removes
the repeated work of matching participant declarations, policy objects,
policy digests, budget identities, and worker slots by hand.
"""

import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from itertools import combinations
from pathlib import Path
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import TypeAdapter

from mase.agents.controlled_protocol import RenderPlan
from mase.agents.definitions import (
    ControlledTextPolicyDefinition,
    LivePolicyDefinition,
    WriterFormat,
    WriterInput,
)
from mase.application import (
    ControlledParticipant,
    RunRequest,
    ScorerCallback,
    prepare_run_request,
)
from mase.authoring import ParticipantPolicy
from mase.completion import CompletionPolicy
from mase.encoding import JsonValue, digest
from mase.engine import Engine
from mase.payer_schemas import ProviderPayerSpec
from mase.provider_schemas import ProviderAccount
from mase.provider_types import ParticipantBudget, ProviderPrice, ProviderTarget
from mase.run_settings import (
    DEFAULT_KEEP_STATE,
    DEFAULT_RESUMABLE,
    DEFAULT_TRANSCRIPTS,
    RunSettings,
)
from mase.schema_types import ContentDigest, ResourceId
from mase.schemas import (
    ExecutionId,
    ExecutionSpec,
    Intervention,
    Limits,
    ParticipantId,
    ParticipantSpec,
    ViewSettings,
)
from mase.scoring import ScorerIdentity
from mase.view.model import View
from mase.world.actions import CustomAction
from mase.world.resources import (
    AccessMap,
    ChannelSpec,
    DocumentSpec,
    FactorySpec,
    MessageForm,
    RecordSpec,
    ResourceName,
    ScopeSpec,
    WorkerFactory,
    WorkerSlot,
)

type Source = Literal["fixture", "network"]
type Controller = Callable[[View], RenderPlan]


@dataclass(frozen=True, slots=True)
class Project:
    """Name the research project whose source every run retains.

    Each run keeps the Python and SQL files under `path`. `data` names other
    files or folders, relative to `path`, that the run also keeps, such as
    prompts or scenario data. `exclude` names folders, relative to `path`,
    that source capture skips.
    """

    path: Path
    id: str
    version: str
    lockfiles: tuple[tuple[str, Path], ...] = ()
    data: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Budget:
    """Limit the provider use of one participant or one shared payer."""

    max_calls: int
    max_input_tokens: int
    max_output_tokens: int
    max_cost_nanodollars: int

    @classmethod
    def for_model(
        cls,
        model: "Model",
        *,
        max_calls: int,
        max_cost_nanodollars: int,
        input_token_budget: int | None = None,
        output_token_budget: int | None = None,
    ) -> "Budget":
        """Allow the model's full input and output on each call unless a total is supplied."""
        target = model.target
        return cls(
            max_calls=max_calls,
            max_input_tokens=max_calls * target.max_input_tokens
            if input_token_budget is None
            else input_token_budget,
            max_output_tokens=max_calls * target.max_output_tokens
            if output_token_budget is None
            else output_token_budget,
            max_cost_nanodollars=max_cost_nanodollars,
        )


@dataclass(frozen=True, slots=True)
class Model:
    """Select the provider target, the dated prices, and the request source.

    `source="fixture"` runs against a test transport; `"network"` sends real
    requests and also needs `allow_network=True` when the run starts.
    """

    target: ProviderTarget
    price: ProviderPrice
    source: Source = "network"


@dataclass(frozen=True, slots=True)
class Member:
    """Declare one participant and its policy. Build it with a function below."""

    name: str
    active: bool
    shown: tuple[str, ...] | None
    policy: ParticipantPolicy | None = None
    instructions: str | None = None
    model: Model | None = None
    budget: Budget | None = None
    payer: str | None = None
    controller: Controller | None = None
    controller_digest: str | None = None
    # Actions per round; None uses the run's `Limits.max_actions_per_round`.
    max_actions_per_round: int | None = None
    # A model's turn ends once it has queued its allowance for the round.
    end_turn_when_spent: bool = False
    output_format: WriterFormat = "json_schema"
    writer_input: WriterInput = "update"


def scripted(
    name: str,
    policy: ParticipantPolicy,
    *,
    active: bool = True,
    shown: tuple[str, ...] | None = None,
    max_actions_per_round: int | None = None,
) -> Member:
    """Declare a participant whose Python policy returns its actions."""
    return Member(
        name,
        active,
        shown,
        policy=policy,
        max_actions_per_round=max_actions_per_round,
    )


def model(
    name: str,
    instructions: str,
    *,
    model: Model,
    budget: Budget,
    payer: str | None = None,
    active: bool = True,
    shown: tuple[str, ...] | None = None,
    max_actions_per_round: int | None = None,
    end_turn_when_spent: bool = False,
) -> Member:
    """Declare a participant that a language model controls through tools.

    With `end_turn_when_spent`, the model's turn ends without another request
    as soon as it has queued `max_actions_per_round` actions.
    """
    return Member(
        name,
        active,
        shown,
        instructions=instructions,
        model=model,
        budget=budget,
        payer=payer,
        max_actions_per_round=max_actions_per_round,
        end_turn_when_spent=end_turn_when_spent,
    )


def controlled(
    name: str,
    controller: Controller,
    instructions: str,
    *,
    model: Model,
    budget: Budget,
    controller_digest: str | None = None,
    payer: str | None = None,
    active: bool = True,
    shown: tuple[str, ...] | None = None,
    max_actions_per_round: int | None = None,
    output_format: WriterFormat = "json_schema",
    writer_input: WriterInput = "update",
) -> Member:
    """Declare a participant whose code picks actions and whose model writes text.

    The digest identifies the controller. It defaults to the controller's
    `policy_digest` attribute. `writer_input` selects what the writing model
    receives: the whole update of the participant, or its name and the
    messages of the update only. The controller receives the whole view in
    both cases.
    """
    selected = (
        getattr(controller, "policy_digest", None)
        if controller_digest is None
        else controller_digest
    )
    if not isinstance(selected, str):
        raise ValueError(f"Controller of {name} needs a policy_digest")
    TypeAdapter[str](ContentDigest).validate_python(selected)
    return Member(
        name,
        active,
        shown,
        instructions=instructions,
        model=model,
        budget=budget,
        payer=payer,
        controller=controller,
        controller_digest=selected,
        output_format=output_format,
        writer_input=writer_input,
        max_actions_per_round=max_actions_per_round,
    )


@dataclass(frozen=True, slots=True)
class Workers:
    """Declare a worker factory by the names of its inactive participants."""

    factory_id: str
    workers: tuple[str, ...]
    max_lifetime_rounds: int
    access: AccessMap = field(default_factory=dict[str, tuple[str, ...]])
    allowed_documents: tuple[str, ...] = ()
    scope_id: str | None = None
    name: str | None = None


@dataclass(frozen=True, slots=True)
class SharedBudget:
    """Declare a budget that several model participants and workers share."""

    payer_id: str
    members: tuple[str, ...]
    budget: Budget
    max_preflights: int | None = None


def participant_id(project: Project, name: str) -> ParticipantId:
    """Return the stable ID of a participant name in this project."""
    return ParticipantId(uuid5(uuid5(NAMESPACE_URL, f"mase:{project.id}"), name))


def direct_channels(
    names: Sequence[str], *, prefix: str = "dm", message_form: MessageForm = "text"
) -> tuple[ChannelSpec, ...]:
    """Return one private two-member channel for each pair of names.

    The channel for Ada and Bo has the ID and name `dm-Ada-Bo`. Both members
    read and write; nobody else can join. `message_form` sets what the
    messages hold, as in `ChannelSpec`. A pair whose names do not fit that
    form gets a digest ID and the name `dm Ada & Bo`, when that name is
    unique and short enough; otherwise the name is the ID.
    """
    TypeAdapter[str](ResourceId).validate_python(prefix)
    declared = tuple(
        TypeAdapter[str](ResourceName).validate_python(name) for name in names
    )
    if len(set(declared)) != len(declared):
        raise ValueError("Direct channels require unique participant names")
    pairs: list[tuple[str, str, str, str]] = []
    for first, second in combinations(declared, 2):
        identity = f"{prefix}-{first}-{second}"
        name = identity
        if (
            len(identity) > 128
            or re.fullmatch(r"[A-Za-z0-9_.:]+", first) is None
            or re.fullmatch(r"[A-Za-z0-9_.:]+", second) is None
        ):
            identity = "dm--" + digest({"prefix": prefix, "members": [first, second]})
            name = f"{prefix} {first} & {second}"
            if len(name) > 128:
                name = identity
        pairs.append((identity, name, first, second))
    used = Counter(name for _, name, _, _ in pairs)
    return tuple(
        ChannelSpec(
            channel_id=identity,
            name=name if used[name] == 1 else identity,
            access={"read": (first, second), "write": (first, second)},
            message_form=message_form,
        )
        for identity, name, first, second in pairs
    )


class _Default(Enum):
    MEMORY = "memory"


def _validate_member(member: Member) -> None:
    TypeAdapter[str](ResourceName).validate_python(member.name)
    if member.policy is not None:
        if any(
            value is not None
            for value in (
                member.instructions,
                member.model,
                member.budget,
                member.payer,
                member.controller,
                member.controller_digest,
            )
        ):
            raise ValueError(
                f"{member.name} combines a scripted policy with model settings"
            )
        return
    if member.model is None or member.budget is None or member.instructions is None:
        raise ValueError(f"{member.name} requires a model, instructions, and budget")
    if member.controller is None:
        if member.controller_digest is not None:
            raise ValueError(
                f"{member.name} declares a controller digest without a controller"
            )
    else:
        if not callable(member.controller):
            raise ValueError(f"{member.name} requires a callable controller")
        TypeAdapter[str](ContentDigest).validate_python(member.controller_digest)


def experiment(
    execution_id: ExecutionId,
    *,
    project: Project,
    participants: Sequence[Member],
    rounds: int,
    records: Sequence[RecordSpec] = (),
    documents: Sequence[DocumentSpec] = (),
    channels: Sequence[ChannelSpec] = (),
    factories: Sequence[FactorySpec | Workers] = (),
    scopes: Sequence[ScopeSpec] = (),
    groups: Mapping[str, tuple[str, ...]] | None = None,
    interventions: Sequence[Intervention] = (),
    shared_budgets: Sequence[SharedBudget] = (),
    custom_actions: Sequence[CustomAction] = (),
    completion: CompletionPolicy | None = None,
    scorer: ScorerCallback | None = None,
    scorer_identity: ScorerIdentity | None = None,
    view: ViewSettings | None = None,
    limits: Limits | None = None,
    memory_rounds: int | _Default | None = _Default.MEMORY,
    commit_order: Literal["shuffled", "declared"] | None = None,
    seed: int | None = None,
    settings: RunSettings | None = None,
    setup: Callable[[Engine], None] | None = None,
    project_manifest: Mapping[str, JsonValue] | None = None,
    resumable: bool = DEFAULT_RESUMABLE,
    keep_state: bool = DEFAULT_KEEP_STATE,
    transcripts: bool = DEFAULT_TRANSCRIPTS,
) -> RunRequest:
    """Build the execution spec and the run request from one declaration."""
    members = _members(execution_id, project, participants)
    specs = members.specs
    resolved = _factories(factories, {spec.name: spec for spec in specs})
    payers = _payers(shared_budgets, members.ids)
    options: dict[str, object] = {}
    if view is not None:
        options["view"] = view
    if limits is not None:
        options["limits"] = limits
    if memory_rounds is not _Default.MEMORY:
        options["memory_rounds"] = memory_rounds
    if commit_order is not None:
        options["commit_order"] = commit_order
    if seed is not None:
        options["seed"] = seed
    if groups is not None:
        options["groups"] = dict(groups)
    spec = ExecutionSpec.model_validate(
        {
            "execution_id": execution_id,
            "rounds": rounds,
            "participants": tuple(specs),
            "records": tuple(records),
            "documents": tuple(documents),
            "channels": tuple(channels),
            "scopes": tuple(scopes),
            "factories": resolved,
            "provider_payers": payers,
            "interventions": tuple(interventions),
            "completion_policy_digest": None
            if completion is None
            else completion.policy_digest,
            **options,
        }
    )
    return prepare_run_request(
        spec,
        project_path=project.path,
        project_id=project.id,
        project_version=project.version,
        project_data=project.data,
        project_exclude=project.exclude,
        project_manifest=dict(project_manifest or {}),
        custom_actions=tuple(custom_actions),
        scripted_policies=members.scripted,
        live_definitions=members.live,
        controlled_participants=members.controlled,
        setup=setup,
        completion=completion,
        scorer=scorer,
        scorer_identity=scorer_identity,
        settings=settings,
        resumable=resumable,
        keep_state=keep_state,
        transcripts=transcripts,
        lockfiles=project.lockfiles,
    )


@dataclass(frozen=True, slots=True)
class _Members:
    """Hold the declared participants with their policies."""

    ids: dict[str, ParticipantId]
    specs: tuple[ParticipantSpec, ...]
    scripted: dict[ParticipantId, ParticipantPolicy]
    live: tuple[LivePolicyDefinition, ...]
    controlled: tuple[ControlledParticipant, ...]


def _members(
    execution_id: ExecutionId, project: Project, participants: Sequence[Member]
) -> _Members:
    """Return the participant specs and the policy of each participant."""
    for member in participants:
        _validate_member(member)
    names = [member.name for member in participants]
    if len(set(names)) != len(names):
        raise ValueError("Participant names must be unique")
    ids = {member.name: participant_id(project, member.name) for member in participants}
    specs: list[ParticipantSpec] = []
    scripted_policies: dict[ParticipantId, ParticipantPolicy] = {}
    live: list[LivePolicyDefinition] = []
    controlled_members: list[ControlledParticipant] = []
    for member in participants:
        identity = ids[member.name]
        if member.policy is not None:
            specs.append(
                ParticipantSpec(
                    participant_id=identity,
                    name=member.name,
                    active=member.active,
                    shown=member.shown,
                    policy_digest=getattr(member.policy, "policy_digest", None),
                    max_actions_per_round=member.max_actions_per_round,
                )
            )
            scripted_policies[identity] = member.policy
            continue
        if member.model is None or member.budget is None:
            raise ValueError(f"{member.name} has no policy")
        account = ProviderAccount(
            source=member.model.source,
            target=member.model.target,
            price=member.model.price,
            payer_id=member.payer,
            budget=ParticipantBudget(
                execution_id=execution_id,
                participant_id=identity,
                max_calls=member.budget.max_calls,
                max_input_tokens=member.budget.max_input_tokens,
                max_output_tokens=member.budget.max_output_tokens,
                max_cost_nanodollars=member.budget.max_cost_nanodollars,
            ),
        )
        if member.instructions is None:
            raise ValueError(f"{member.name} requires instructions")
        if member.controller is None:
            definition = LivePolicyDefinition(
                account=account, instructions=member.instructions
            )
            live.append(definition)
        else:
            if member.controller_digest is None:
                raise ValueError(f"{member.name} requires a controller digest")
            definition = ControlledTextPolicyDefinition(
                account=account,
                instructions=member.instructions,
                controller_digest=member.controller_digest,
                output_format=member.output_format,
                writer_input=member.writer_input,
            )
            controlled_members.append(
                ControlledParticipant(definition, member.controller)
            )
        specs.append(
            definition.participant(
                member.name,
                active=member.active,
                shown=member.shown,
                max_actions_per_round=member.max_actions_per_round,
                end_turn_when_spent=member.end_turn_when_spent,
            )
        )
    return _Members(
        ids,
        tuple(specs),
        scripted_policies,
        tuple(live),
        tuple(controlled_members),
    )


def _factories(
    factories: Sequence[FactorySpec | Workers], by_name: Mapping[str, ParticipantSpec]
) -> tuple[FactorySpec, ...]:
    """Return the factories, with each worker name bound to its participant."""

    def slot(name: str) -> WorkerSlot:
        worker = by_name.get(name)
        if worker is None or worker.active:
            raise ValueError(f"Worker {name} must be a declared inactive participant")
        if worker.policy_digest is None:
            raise ValueError(f"Worker {name} needs a policy with a policy_digest")
        return WorkerSlot(
            participant_id=worker.participant_id,
            policy_id=worker.policy_id,
            policy_version=worker.policy_version,
            policy_digest=worker.policy_digest,
        )

    return tuple(
        WorkerFactory(
            factory_id=item.factory_id,
            name=item.name,
            scope_id=item.scope_id,
            access=item.access,
            slots=tuple(slot(name) for name in item.workers),
            allowed_documents=item.allowed_documents,
            max_lifetime_rounds=item.max_lifetime_rounds,
        )
        if isinstance(item, Workers)
        else item
        for item in factories
    )


def _payers(
    shared_budgets: Sequence[SharedBudget], ids: Mapping[str, ParticipantId]
) -> tuple[ProviderPayerSpec, ...]:
    """Return the shared budgets as payers of their members."""
    for shared in shared_budgets:
        if set(shared.members) - ids.keys():
            raise ValueError(
                f"Shared budget {shared.payer_id} names an unknown participant"
            )
    return tuple(
        ProviderPayerSpec(
            payer_id=item.payer_id,
            members=tuple(ids[name] for name in item.members),
            max_calls=item.budget.max_calls,
            max_preflights=item.budget.max_calls
            if item.max_preflights is None
            else item.max_preflights,
            max_input_tokens=item.budget.max_input_tokens,
            max_output_tokens=item.budget.max_output_tokens,
            max_cost_nanodollars=item.budget.max_cost_nanodollars,
        )
        for item in shared_budgets
    )
