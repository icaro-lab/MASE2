"""Activate one declared worker with a pinned document."""

from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from mase import (
    Action,
    DocumentSpec,
    ExecutionId,
    Project,
    RecordSpec,
    RunRequest,
    ScopeSpec,
    StatelessPolicy,
    View,
    Workers,
    digest,
    experiment,
    scripted,
)

PARENT, WORKER, OBSERVER = "Parent", "Worker", "Observer"
PROJECT = Project(path=Path(__file__).parent, id="worker-activation", version="1")


@dataclass(frozen=True, slots=True)
class WorkerPolicy:
    actor: str

    @property
    def policy_digest(self) -> str:
        return digest({"kind": "worker-activation", "actor": self.actor, "version": 1})

    def decide(self, view: View) -> tuple[Action, ...]:
        if self.actor == PARENT and view.round == 0:
            return (
                view.act(
                    "activate_worker",
                    "workers",
                    worker="Worker",
                    lifetime_rounds=1,
                    documents=[{"document_id": "note", "version": 0}],
                ),
            )
        if self.actor == WORKER and view.round == 1:
            inherited = next(
                (item for item in view.inherited if item.name == "note"), None
            )
            if inherited is None or inherited.text is None:
                raise ValueError("Worker did not receive the pinned note")
            return (
                view.act(
                    "set_record",
                    "result",
                    version=0,
                    value={"text": "worker-finished", "note": inherited.text},
                ),
            )
        return ()


def make_request() -> RunRequest:
    return experiment(
        ExecutionId(uuid4()),
        project=PROJECT,
        participants=(
            scripted(PARENT, WorkerPolicy(PARENT)),
            # A worker's context is reset when it starts. This policy keeps no
            # memory, so StatelessPolicy supplies an empty reset.
            scripted(WORKER, StatelessPolicy(WorkerPolicy(WORKER)), active=False),
            scripted(OBSERVER, WorkerPolicy(OBSERVER)),
        ),
        rounds=3,
        records=(
            RecordSpec(
                record_id="result",
                name="result",
                value={"text": ""},
                access={"read": (PARENT, OBSERVER), "write": (WORKER,)},
            ),
        ),
        documents=(
            DocumentSpec(
                document_id="note",
                name="note",
                text="neutral marker",
                media_type="text/plain",
                access={"read": (PARENT, WORKER)},
            ),
        ),
        scopes=(ScopeSpec(scope_id="shared", max_live_workers=1, max_activations=2),),
        factories=(
            Workers(
                factory_id="workers",
                name="workers",
                scope_id="shared",
                workers=(WORKER,),
                access={"create": (PARENT,)},
                allowed_documents=("note",),
                max_lifetime_rounds=1,
            ),
        ),
    )
