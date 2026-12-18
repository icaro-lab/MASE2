"""Route two source records through a diamond and record a correction."""

from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from mase import (
    Action,
    ChannelSpec,
    ExecutionId,
    Project,
    RecordSpec,
    RunRequest,
    View,
    digest,
    experiment,
    scripted,
)

A, B, C, D = "A", "B", "C", "D"
PROJECT = Project(path=Path(__file__).parent, id="source-routes", version="1")
SOURCE = "The neutral marker is blue."
CORRECTION = "The neutral marker is green."


@dataclass(frozen=True, slots=True)
class RoutePolicy:
    actor: str

    @property
    def policy_digest(self) -> str:
        return digest({"kind": "source-route", "actor": self.actor, "version": 1})

    def decide(self, view: View) -> tuple[Action, ...]:
        actions: list[Action] = []
        if self.actor == A and view.round in (0, 2):
            record = view.record("source-one")
            if record is not None and isinstance(record.value, dict):
                actions.extend(
                    view.act(
                        "send_message",
                        channel,
                        body={
                            "source": "source-one",
                            "version": record.version,
                            "text": record.value.get("text"),
                        },
                    )
                    for channel in ("ab", "ac")
                )
        if self.actor == A and view.round == 1:
            actions.append(
                view.act(
                    "set_record",
                    "source-one",
                    value={"source_id": "source-one", "text": CORRECTION},
                )
            )
        if self.actor == B and view.round == 0:
            record = view.record("source-two")
            if record is not None and isinstance(record.value, dict):
                actions.append(
                    view.act(
                        "send_message",
                        "bd",
                        body={
                            "source": "source-two",
                            "version": record.version,
                            "text": record.value.get("text"),
                        },
                    )
                )
        if self.actor in (B, C) and view.round in (1, 3):
            output = "bd" if self.actor == B else "cd"
            for message in view.messages:
                if isinstance(message.body, dict):
                    actions.append(view.act("send_message", output, body=message.body))
        return tuple(actions)


def make_request() -> RunRequest:
    return experiment(
        ExecutionId(uuid4()),
        project=PROJECT,
        participants=(
            scripted(A, RoutePolicy(A), shown=("source-one",)),
            *(scripted(name, RoutePolicy(name)) for name in (B, C, D)),
        ),
        rounds=5,
        records=(
            RecordSpec(
                record_id="source-one",
                name="source-one",
                value={"source_id": "source-one", "text": SOURCE},
                access={"read": ("A",), "write": ("A",)},
            ),
            RecordSpec(
                record_id="source-two",
                name="source-two",
                value={"source_id": "source-two", "text": SOURCE},
                access={"read": ("B",)},
            ),
        ),
        channels=tuple(
            ChannelSpec(
                channel_id=name,
                name=name,
                access={"read": (sender, receiver), "write": (sender,)},
                message_form="body",
            )
            for name, sender, receiver in (
                ("ab", "A", "B"),
                ("ac", "A", "C"),
                ("bd", "B", "D"),
                ("cd", "C", "D"),
            )
        ),
    )
