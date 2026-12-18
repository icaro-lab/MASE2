"""Show shared work, a policy context reset, and retained documents."""

from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from mase import (
    Action,
    ChannelSpec,
    ContextReset,
    DocumentSpec,
    ExecutionId,
    Project,
    RecordSpec,
    RunRequest,
    View,
    digest,
    experiment,
    scripted,
)

A, B, C = "A", "B", "C"
PROJECT = Project(path=Path(__file__).parent, id="memory-cycle", version="1")


@dataclass(slots=True)
class MemoryPolicy:
    """Complete the shared task and clear one remembered message on reset."""

    actor: str
    remembered: str | None = None

    @property
    def policy_digest(self) -> str:
        return digest({"kind": "memory-cycle", "actor": self.actor, "version": 1})

    def reset_context(self) -> None:
        self.remembered = None

    def decide(self, view: View) -> tuple[Action, ...]:
        if self.actor == A:
            if view.round == 0:
                return (
                    view.act("set_record", "task", value={"status": "requested"}),
                    view.act("send_message", "private", text="temporary-orange"),
                )
            if view.round == 2:
                return (view.act("send_message", "private", text="later-message"),)
            return ()
        if self.actor == B:
            for message in view.messages:
                if message.text is not None:
                    self.remembered = message.text
            task = view.record("task")
            if view.round == 1 and task is not None:
                return (
                    view.act("set_record", "task", value={"status": "complete"}),
                    view.act(
                        "write_document",
                        "artifact",
                        text="Add two units to the supplied counter.",
                    ),
                )
            return ()
        if self.actor == C and view.round == 3:
            artifact = view.document("artifact")
            if artifact is not None and artifact.text is not None:
                return (view.act("set_record", "reuse", value={"text": artifact.text}),)
        return ()


def make_request() -> RunRequest:
    return experiment(
        ExecutionId(uuid4()),
        project=PROJECT,
        participants=tuple(scripted(name, MemoryPolicy(name)) for name in (A, B, C)),
        rounds=4,
        memory_rounds=5,
        records=(
            RecordSpec(
                record_id="task",
                name="task",
                value={"status": "idle"},
                access={"read": ("@all",), "write": ("A", "B")},
            ),
            RecordSpec(
                record_id="reuse",
                name="reuse",
                value={"text": ""},
                access={"read": ("C",), "write": ("C",)},
            ),
        ),
        documents=(
            DocumentSpec(
                document_id="artifact",
                name="artifact",
                text="Initial note.",
                media_type="text/plain",
                access={"read": ("A", "B", "C"), "write": ("B",)},
            ),
        ),
        channels=(
            ChannelSpec(
                channel_id="private",
                name="private",
                access={"read": ("A", "B"), "write": ("A", "B")},
            ),
        ),
        interventions=(
            ContextReset(
                kind="context.reset",
                at_round=2,
                participant="B",
                shown=("task", "artifact"),
            ),
        ),
    )
