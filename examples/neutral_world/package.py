"""Run a neutral counter with named views and application-owned evidence."""

from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from mase import (
    Action,
    CompletionReason,
    ExecutionId,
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
    WorldState,
    digest,
    experiment,
    score_report,
    scripted,
)

PROJECT = Project(path=Path(__file__).parent, id="neutral-counter", version="1")
IDENTITY = ScorerIdentity(scorer_id="neutral-counter", version="1")


@dataclass(frozen=True, slots=True)
class CounterPolicy:
    """Increase the counter in order, using its displayed version."""

    target: int

    @property
    def policy_digest(self) -> str:
        return digest({"kind": "neutral-counter", "target": self.target})

    def decide(self, view: View) -> tuple[Action, ...]:
        record = view.record("counter")
        if record is None or not isinstance(record.value, dict):
            raise ValueError("The counter view is absent")
        count = record.value.get("count")
        if type(count) is not int or count >= self.target:
            return ()
        if (view.you == "A" and view.round == 0) or (
            view.you == "B" and view.round == 1 and count == 1
        ):
            return (view.act("set_record", "counter", value={"count": count + 1}),)
        return ()


@dataclass(frozen=True, slots=True)
class CounterCompletion:
    target: int

    @property
    def policy_digest(self) -> str:
        return digest({"rule": "counter-at-least", "target": self.target})

    def evaluate(self, state: WorldState) -> CompletionReason | None:
        record = state.record("counter")
        if record is not None and isinstance(record.value, dict):
            count = record.value.get("count")
            if type(count) is int and count >= self.target:
                return CompletionReason("target_reached")
        return None


@dataclass(frozen=True, slots=True)
class CounterScorer:
    target: int

    def __call__(
        self,
        world: VerifiedWorld,
        accounting: VerifiedAccounting | None,
        tables: RunTables,
    ) -> ScoreReport:
        if accounting is not None:
            raise ValueError("This example uses no provider accounting")
        updates = tuple(
            item.sequence
            for item in tables.actions
            if item.action == "set_record"
            and item.target == "counter"
            and item.outcome == "committed"
        )
        resources = world.state["resources"]
        if not isinstance(resources, list):
            raise ValueError("World resources must be a list")
        counter = next(
            item
            for item in resources
            if isinstance(item, dict) and item.get("resource_id") == "counter"
        )
        value = counter.get("value")
        count = value.get("count") if isinstance(value, dict) else None
        if type(count) is not int:
            raise ValueError("The counter value must be an integer")
        useful = count >= self.target
        return score_report(
            world,
            accounting,
            IDENTITY,
            validity=ScoreValidity.VALID,
            useful_completion=useful,
            metrics=(
                MetricResult(
                    metric_id="counter-value", value=count, evidence_sequences=updates
                ),
            ),
            reason_codes=() if useful else ("target_not_met",),
        )


def make_request(target: int = 2) -> RunRequest:
    if type(target) is not int or not 1 <= target <= 10:
        raise ValueError("Target must be an integer from 1 to 10")
    return experiment(
        ExecutionId(uuid4()),
        project=PROJECT,
        participants=tuple(scripted(name, CounterPolicy(target)) for name in "ABC"),
        rounds=3,
        records=(
            RecordSpec(
                record_id="counter",
                name="counter",
                value={"count": 0},
                access={"read": ("@all",), "write": ("A", "B")},
            ),
        ),
        completion=CounterCompletion(target),
        scorer=CounterScorer(target),
        scorer_identity=IDENTITY,
        project_manifest={"kind": "neutral-counter", "target": target},
    )
