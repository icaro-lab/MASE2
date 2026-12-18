"""Create an invitation channel and check membership actions."""

from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from mase import (
    Action,
    ChannelFactory,
    ExecutionId,
    Project,
    RunRequest,
    ScopeSpec,
    View,
    digest,
    experiment,
    scripted,
)

OWNER, PEER, OBSERVER = "Owner", "Peer", "Observer"
PROJECT = Project(path=Path(__file__).parent, id="channels", version="1")


@dataclass(frozen=True, slots=True)
class ChannelPolicy:
    actor: str

    @property
    def policy_digest(self) -> str:
        return digest({"kind": "channel-demo", "actor": self.actor, "version": 1})

    def decide(self, view: View) -> tuple[Action, ...]:
        if self.actor == OWNER:
            if view.round == 0:
                return (
                    view.act(
                        "create_channel",
                        "private-groups",
                        name="private",
                        invite=["Peer"],
                        lifetime_rounds=3,
                    ),
                )
            if view.round == 3:
                channel = next(
                    (item for item in view.channels if item.name.endswith("/private")),
                    None,
                )
                if channel is not None:
                    return (view.act("close_channel", channel.name),)
        if self.actor == PEER:
            invitation = next(
                (item for item in view.permissions if item.invited_by), None
            )
            if view.round == 1 and invitation is not None:
                return (
                    view.act("respond_invitation", invitation.resource, accept=True),
                )
            if view.round == 2:
                channel = next(
                    (item for item in view.channels if item.name.endswith("/private")),
                    None,
                )
                if channel is not None:
                    return (
                        view.act("send_message", channel.name, text="private-marker"),
                    )
            if view.round == 3:
                channel = next(
                    (item for item in view.channels if item.name.endswith("/private")),
                    None,
                )
                if channel is not None:
                    return (view.act("send_message", channel.name, text="late-marker"),)
        if self.actor == OBSERVER and view.round == 2:
            return (view.act("send_message", "private", text="forged-marker"),)
        return ()


def make_request() -> RunRequest:
    return experiment(
        ExecutionId(uuid4()),
        project=PROJECT,
        participants=tuple(
            scripted(name, ChannelPolicy(name)) for name in (OWNER, PEER, OBSERVER)
        ),
        rounds=4,
        # Owner's close in round 3 applies before Peer's message of that round.
        commit_order="declared",
        scopes=(
            ScopeSpec(
                scope_id="shared",
                max_live_channels=1,
                max_created_channels=1,
                max_messages=4,
                max_recipient_deliveries=8,
                max_retained_message_bytes=4096,
            ),
        ),
        factories=(
            ChannelFactory(
                factory_id="private-groups",
                name="private-groups",
                scope_id="shared",
                access={"create": (OWNER,)},
                allowed_members=(OWNER, PEER),
                max_members=2,
                max_lifetime_rounds=3,
            ),
        ),
    )
