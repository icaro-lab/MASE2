"""Project authorized factory choices from the fixed round state."""

from typing import TYPE_CHECKING

from mase.schema_types import ParticipantId
from mase.world.access import CREATE, READ, RowStatus
from mase.world.content import (
    ChannelChoices,
    DocumentChoices,
    FactoryChoices,
    PinChoice,
    SlotChoice,
    WorkerChoices,
)
from mase.world.resources import ChannelFactory, DocumentFactory, WorkerFactory
from mase.world.state import StateView, usage_key

if TYPE_CHECKING:
    from mase.world.rules import RuleContext


def factory_details(
    state: StateView, context: "RuleContext", actor: ParticipantId
) -> dict[str, FactoryChoices]:
    """Show enabled factory choices without private policies or global usage."""
    spec = context.spec
    result: dict[str, FactoryChoices] = {}
    if not spec.view.show_factory_details:
        return result
    for factory in spec.factories:
        access = state.row(actor, factory.factory_id, CREATE)
        if access is None or access.status is not RowStatus.ACTIVE:
            continue
        used = state.usage(usage_key(None, factory.factory_id, actor)).get("created", 0)
        remaining = (
            None
            if isinstance(factory, WorkerFactory) or factory.max_per_creator is None
            else max(0, factory.max_per_creator - used)
        )
        if isinstance(factory, DocumentFactory):
            result[factory.factory_id] = DocumentChoices(
                allowed_types=tuple(factory.allowed_types),
                max_bytes=min(factory.max_bytes, spec.limits.max_document_bytes),
                remaining_creations=remaining,
            )
        elif isinstance(factory, ChannelFactory):
            result[factory.factory_id] = ChannelChoices(
                join_mode=factory.join_mode.value,
                inviters=factory.inviters.value,
                allow_leave=factory.allow_leave,
                max_members=factory.max_members,
                max_lifetime_rounds=factory.max_lifetime_rounds,
                remaining_creations=remaining,
                allowed_members=tuple(
                    str(item) for item in context.index.resolve(factory.allowed_members)
                ),
            )
        else:
            pins: list[PinChoice] = []
            for identity in factory.allowed_documents:
                row = state.row(actor, identity, READ)
                resource = state.resource(identity)
                if (
                    row is not None
                    and row.status is RowStatus.ACTIVE
                    and resource is not None
                ):
                    pins.append(PinChoice(identity, resource.version))
            result[factory.factory_id] = WorkerChoices(
                max_lifetime_rounds=factory.max_lifetime_rounds,
                slots=tuple(
                    SlotChoice(
                        str(slot.participant_id),
                        not state.participant(slot.participant_id).active
                        and state.open_worker(slot.participant_id) is None,
                    )
                    for slot in factory.slots
                ),
                documents=tuple(pins),
            )
    return result
