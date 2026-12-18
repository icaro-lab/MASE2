"""Declare one live participant and one scripted peer."""

from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

from mase import (
    Action,
    ExecutionId,
    ExecutionSpec,
    Limits,
    LivePolicyDefinition,
    ParticipantBudget,
    ParticipantId,
    ParticipantPolicy,
    ParticipantSpec,
    ProviderAccount,
    RecordSpec,
    ResolvedTarget,
    RunRequest,
    View,
    digest,
    prepare_run_request,
)
from mase.provider_types import ProviderPrice, ProviderTarget

LIVE = ParticipantId(UUID(int=201))
PEER = ParticipantId(UUID(int=202))
MAX_COST_NANODOLLARS = 10_000_000
INSTRUCTIONS = (
    "Set the signal record to the text wiring-ok once. Then finish your turn."
)


@dataclass(frozen=True, slots=True)
class IdlePeer(ParticipantPolicy):
    @property
    def policy_digest(self) -> str:
        return digest({"kind": "idle-peer", "version": 1})

    def decide(self, view: View) -> tuple[Action, ...]:
        return ()


@dataclass(frozen=True, slots=True)
class WiringPackage:
    spec: ExecutionSpec
    definition: LivePolicyDefinition

    @property
    def peer_policies(self) -> dict[ParticipantId, ParticipantPolicy]:
        return {PEER: IdlePeer()}

    @property
    def application_request(self) -> RunRequest:
        return prepare_run_request(
            self.spec,
            project_path=Path(__file__).parent,
            project_id="provider-wiring",
            project_version="1",
            project_manifest={
                "kind": "provider-wiring",
                "definition": self.definition.model_dump(mode="json"),
                "spec": self.spec.model_dump(mode="json"),
            },
            scripted_policies=self.peer_policies,
            live_definitions=(self.definition,),
        )


def make_package(
    *,
    source: str,
    price: ProviderPrice,
    target: ProviderTarget | None = None,
    max_cost_nanodollars: int = MAX_COST_NANODOLLARS,
    max_output_tokens: int = 256,
    max_input_tokens: int = 4096,
    rounds: int = 1,
    execution_id: ExecutionId | None = None,
    wall_limit_seconds: int | None = None,
    request_timeout_seconds: int | None = None,
) -> WiringPackage:
    if type(rounds) is not int or rounds not in (1, 2):
        raise ValueError("Provider wiring requires one or two rounds")
    if source not in ("fixture", "network"):
        raise ValueError("Set the response source to fixture or network.")
    if target is not None and request_timeout_seconds is not None:
        raise ValueError("Set the timeout on the supplied provider target")
    identity = execution_id if execution_id is not None else ExecutionId(uuid4())
    selected = target or ResolvedTarget(
        max_input_tokens=max_input_tokens,
        max_output_tokens=max_output_tokens,
        max_request_bytes=16_384,
        max_response_bytes=32_768,
        timeout_seconds=30
        if request_timeout_seconds is None
        else request_timeout_seconds,
    )
    account = ProviderAccount(
        source=source,
        target=selected,
        price=price,
        budget=ParticipantBudget(
            execution_id=identity,
            participant_id=LIVE,
            # A turn with a tool call needs a second request to end the turn.
            max_calls=2 * rounds,
            max_input_tokens=2 * rounds * selected.max_input_tokens,
            max_output_tokens=2 * rounds * selected.max_output_tokens,
            max_cost_nanodollars=max_cost_nanodollars,
        ),
    )
    definition = LivePolicyDefinition(account=account, instructions=INSTRUCTIONS)
    peer = IdlePeer()
    spec = ExecutionSpec(
        execution_id=identity,
        rounds=rounds,
        participants=(
            definition.participant("Wiring participant"),
            ParticipantSpec(
                participant_id=PEER,
                name="Idle peer",
                policy_digest=peer.policy_digest,
            ),
        ),
        records=(
            RecordSpec(
                record_id="signal",
                name="signal",
                value="",
                access={"read": ("Idle peer",), "write": ("Wiring participant",)},
            ),
        ),
        limits=Limits(
            max_actions_per_round=1,
            wall_limit_seconds=rounds * 30
            if wall_limit_seconds is None
            else wall_limit_seconds,
        ),
    )
    return WiringPackage(spec, definition)
