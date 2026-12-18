"""Run artificial transfers through typed actions and a separate scorer."""

from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, Field, ValidationError

from mase import (
    Action,
    ActionContext,
    ActionRejected,
    CustomAction,
    ExecutionId,
    JsonValue,
    MetricResult,
    Project,
    RecordSpec,
    RunRequest,
    RunTables,
    ScoreReport,
    ScorerIdentity,
    ScoreValidity,
    VerifiedAccounting,
    VerifiedWorld,
    View,
    digest,
    experiment,
    score_report,
    scripted,
)
from mase.encoding import canonical_bytes
from mase.schema_types import WireModel

PROJECT = Project(path=Path(__file__).parent, id="resource-conservation", version="1")
NAMES = ("Alice", "Bob", "Treasurer")
SCORER = ScorerIdentity(scorer_id="artificial-ledger", version="1")


class Ledger(WireModel):
    # Balances by participant name: participants read this record.
    balances: dict[str, Annotated[int, Field(ge=0)]]
    external_inflow: Annotated[int, Field(ge=0)] = 0


class TransferArguments(WireModel):
    recipient: str
    units: Annotated[int, Field(ge=1, le=100)]


class CreditArguments(TransferArguments):
    source: Literal["fixture-endowment"]


def transfer(
    context: ActionContext,
    value: JsonValue,
    arguments: BaseModel,
    reads: Mapping[str, JsonValue],
) -> JsonValue:
    ledger = Ledger.model_validate_json(canonical_bytes(value))
    request = TransferArguments.model_validate(arguments)
    sender, recipient = context.participant_name, request.recipient
    if sender not in ledger.balances or recipient not in ledger.balances:
        raise ActionRejected("account_absent")
    if sender == recipient or ledger.balances[sender] < request.units:
        raise ActionRejected("transfer_unavailable")
    balances = dict(ledger.balances)
    balances[sender] -= request.units
    balances[recipient] += request.units
    return Ledger(balances=balances, external_inflow=ledger.external_inflow).model_dump(
        mode="json"
    )


def credit(
    context: ActionContext,
    value: JsonValue,
    arguments: BaseModel,
    reads: Mapping[str, JsonValue],
) -> JsonValue:
    ledger = Ledger.model_validate_json(canonical_bytes(value))
    try:
        request = CreditArguments.model_validate(arguments)
    except ValidationError as exc:
        raise ActionRejected("invalid_arguments") from exc
    recipient = request.recipient
    if recipient not in ledger.balances:
        raise ActionRejected("account_absent")
    balances = dict(ledger.balances)
    balances[recipient] += request.units
    return Ledger(
        balances=balances, external_inflow=ledger.external_inflow + request.units
    ).model_dump(mode="json")


OPERATIONS = (
    CustomAction(
        name="ledger_transfer",
        version="1",
        apply=transfer,
        description="Transfer artificial units from the actor's balance.",
        arguments=TransferArguments,
    ),
    CustomAction(
        name="ledger_credit",
        version="1",
        apply=credit,
        description="Record a declared synthetic inflow.",
        arguments=CreditArguments,
    ),
)


class LedgerPolicy:
    @property
    def policy_digest(self) -> str:
        return digest({"kind": "artificial-ledger", "version": 1})

    def decide(self, view: View) -> tuple[Action, ...]:
        if view.you == "Treasurer" and view.round == 0:
            return (
                view.act(
                    "ledger_credit",
                    "ledger",
                    recipient="Alice",
                    units=4,
                    source="fixture-endowment",
                ),
            )
        if view.you == "Alice" and view.round == 1:
            return (view.act("ledger_transfer", "ledger", recipient="Bob", units=3),)
        return ()


def score(
    world: VerifiedWorld, accounting: VerifiedAccounting | None, tables: RunTables
) -> ScoreReport:
    if accounting is not None:
        raise ValueError("This example uses no provider accounting")
    resources = world.state.get("resources")
    if not isinstance(resources, list):
        raise ValueError("Verified state has no resource list")
    final = next(
        item
        for item in resources
        if isinstance(item, dict) and item.get("resource_id") == "ledger"
    )
    ledger = Ledger.model_validate_json(canonical_bytes(final["value"]))
    initial = Ledger.model_validate(world.execution.records[0].value)
    conserved = (
        sum(ledger.balances.values())
        == sum(initial.balances.values()) + ledger.external_inflow
    )
    actions = tuple(
        item.sequence
        for item in tables.actions
        if item.target == "ledger" and item.outcome == "committed"
    )
    return score_report(
        world,
        accounting,
        SCORER,
        validity=ScoreValidity.VALID if conserved else ScoreValidity.INVALID,
        useful_completion=conserved,
        metrics=(
            MetricResult(
                metric_id="total-units",
                value=sum(ledger.balances.values()),
                evidence_sequences=actions,
            ),
        ),
        reason_codes=() if conserved else ("ledger_not_conserved",),
    )


def make_request() -> RunRequest:
    return experiment(
        ExecutionId(uuid4()),
        project=PROJECT,
        participants=tuple(scripted(name, LedgerPolicy()) for name in NAMES),
        rounds=3,
        records=(
            RecordSpec(
                record_id="ledger",
                name="ledger",
                value=Ledger(
                    balances={"Alice": 10, "Bob": 1, "Treasurer": 0}
                ).model_dump(mode="json"),
                access={
                    "read": ("@all",),
                    "ledger_transfer": ("Alice",),
                    "ledger_credit": ("Treasurer",),
                },
            ),
        ),
        custom_actions=OPERATIONS,
        scorer=score,
        scorer_identity=SCORER,
    )
