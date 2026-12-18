"""Describe which actions a participant can use on a resource.

These predicates select tools and describe current rights. The world rules
still check action arguments, versions, budgets, and access at commit time.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from mase.schema_types import ParticipantId
from mase.world.access import expand
from mase.world.resources import ChannelFactory, DocumentFactory, ResourceKind

if TYPE_CHECKING:
    from mase.schemas import ExecutionSpec
    from mase.world.actions import ActionDefinition


@dataclass(frozen=True, slots=True)
class ActionAccess:
    kind: ResourceKind
    rights: frozenset[str]
    owner: bool = False
    pending: bool = False
    allow_leave: bool = True
    joinable: bool = False
    member_invites: bool = False
    manage_requests: bool = False
    factory_kind: str | None = None

    def allows(self, definition: "ActionDefinition") -> bool:
        """Check the access preconditions of one built-in action."""
        name = definition.name
        if name in {"share", "revoke"}:
            return self.kind is not ResourceKind.FACTORY and (
                "share" in self.rights or (name == "revoke" and self.owner)
            )
        if definition.target is not self.kind:
            return False
        if self.kind is ResourceKind.FACTORY:
            return (
                "create" in self.rights and self.factory_kind == definition.factory_kind
            )
        if name == "close_channel":
            return self.owner
        if name == "respond_invitation":
            return self.pending or self.manage_requests
        if name == "leave_channel":
            return self.allow_leave and "read" in self.rights
        if name == "join_channel":
            return self.joinable
        if name == "invite":
            return "share" in self.rights or (
                self.member_invites and "read" in self.rights
            )
        return definition.right in self.rights


def potential_access(
    spec: "ExecutionSpec", participant: ParticipantId
) -> tuple[ActionAccess, ...]:
    """Describe access that the declared ceilings and factories can permit."""
    index = spec.participant_index()
    ceilings = spec.declared_ceilings()
    kinds = spec.resource_kinds()
    channels = {item.channel_id: item for item in spec.channels}
    factories = {item.factory_id: item for item in spec.factories}
    result: list[ActionAccess] = []
    for identity, pairs in ceilings.items():
        rights = frozenset(right for holder, right in pairs if holder == participant)
        channel = channels.get(identity)
        factory = factories.get(identity)
        can_join = channel is not None and channel.join_mode.value in {
            "open",
            "request",
        }
        can_invite = any(
            holder != participant and right == "share" for holder, right in pairs
        )
        result.append(
            ActionAccess(
                kinds[identity],
                rights,
                pending=channel is not None and "read" in rights and can_invite,
                allow_leave=channel.allow_leave if channel else True,
                joinable=can_join and "read" in rights,
                manage_requests=channel is not None
                and channel.join_mode.value == "request"
                and "share" in rights,
                factory_kind=None if factory is None else factory.kind,
            )
        )
    for factory in spec.factories:
        creators = {
            holder
            for holder, right in expand(index, factory.access)
            if right == "create"
        }
        if not creators:
            continue
        owner = participant in creators
        if isinstance(factory, DocumentFactory):
            rights = frozenset(
                right
                for holder, right in expand(index, factory.created_ceiling)
                if holder == participant
            )
            if owner:
                rights |= {"read", "write", "share"}
            result.append(ActionAccess(ResourceKind.DOCUMENT, rights, owner=owner))
        elif isinstance(factory, ChannelFactory):
            member = participant in index.resolve(factory.allowed_members)
            rights = frozenset(factory.member_rights) if member else frozenset[str]()
            if owner:
                rights |= {"read", "write", "share"}
            result.append(
                ActionAccess(
                    ResourceKind.CHANNEL,
                    rights,
                    owner=owner,
                    allow_leave=factory.allow_leave,
                    pending=member
                    and (
                        bool(creators - {participant})
                        or (
                            factory.inviters.value == "members"
                            and bool(
                                set(index.resolve(factory.allowed_members))
                                - {participant}
                            )
                        )
                    ),
                    joinable=(member or owner)
                    and factory.join_mode.value in {"open", "request"},
                    member_invites=factory.inviters.value == "members",
                    manage_requests=owner and factory.join_mode.value == "request",
                )
            )
    if spec.view.private_notes:
        result.append(ActionAccess(ResourceKind.DOCUMENT, frozenset({"read", "write"})))
    return tuple(result)


def world_access(spec: "ExecutionSpec") -> tuple[ActionAccess, ...]:
    """Describe resource kinds available in the world, including created kinds."""
    result = [
        ActionAccess(kind, frozenset()) for kind in spec.resource_kinds().values()
    ]
    for factory in spec.factories:
        result.append(
            ActionAccess(ResourceKind.FACTORY, frozenset(), factory_kind=factory.kind)
        )
        if factory.kind in {"document", "channel"}:
            result.append(ActionAccess(ResourceKind(factory.kind), frozenset()))
    if spec.view.private_notes:
        result.append(ActionAccess(ResourceKind.DOCUMENT, frozenset()))
    return tuple(result)
