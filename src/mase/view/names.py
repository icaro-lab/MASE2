"""Translate participant and resource IDs to the names that agents see.

A participant sees names by default. The `ids` identity view shows participant
IDs instead. A declared resource shows its display name. A created resource
shows `<creator>/<name>`. Decoding accepts only names of resources that the
participant can see in the current view. An unknown name and a hidden name
give the same answer, so a refusal does not reveal hidden resources.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from uuid import UUID

from mase.encoding import JsonValue
from mase.schema_types import ParticipantId
from mase.schemas import ExecutionSpec, IdentityView
from mase.world.resources import ResourceKind


class Ambiguous(ValueError):
    """Report a name that matches resources of more than one kind."""


@dataclass(frozen=True, slots=True)
class Label:
    kind: ResourceKind
    name: str


@dataclass(frozen=True, slots=True)
class Names:
    """Hold the name table of one participant's view in one round."""

    identity_view: IdentityView
    participants: Mapping[ParticipantId, str]
    by_participant: Mapping[str, ParticipantId]
    by_id: Mapping[str, str]
    labels: Mapping[str, Label]
    visible: Mapping[str, tuple[str, ...]]

    @classmethod
    def build(
        cls,
        spec: ExecutionSpec,
        resources: Mapping[str, JsonValue],
        visible: Iterable[str] = (),
    ) -> "Names":
        """Build the table from the view's `resources` map.

        `visible` lists the resource IDs that the participant may name in a
        tool call.
        """
        shown, lookup, by_id = _participant_tables(spec)
        labels: dict[str, Label] = {}
        for resource_id, raw in resources.items():
            if not isinstance(raw, dict):
                raise ValueError("A resource name entry must be an object.")
            kind = ResourceKind(str(raw["kind"]))
            name = str(raw["name"])
            namespace = raw.get("namespace")
            if isinstance(namespace, str):
                owner = shown.get(ParticipantId(UUID(namespace)), namespace)
                name = f"{owner}/{name}"
            labels[resource_id] = Label(kind, name)
        by_name: dict[str, list[str]] = {}
        for resource_id in dict.fromkeys(visible):
            label = labels.get(resource_id)
            if label is not None:
                by_name.setdefault(label.name, []).append(resource_id)
        return cls(
            spec.view.identity_view,
            shown,
            lookup,
            by_id,
            labels,
            {name: tuple(ids) for name, ids in by_name.items()},
        )

    def participant(self, participant_id: str | ParticipantId) -> str:
        """Return the shown name of a participant ID."""
        if isinstance(participant_id, UUID):
            return self.participants.get(participant_id, str(participant_id))
        found = self.by_id.get(participant_id)
        if found is not None:
            return found
        try:
            key = ParticipantId(UUID(participant_id))
        except ValueError:
            return str(participant_id)
        return self.participants.get(key, str(participant_id))

    def resource(self, resource_id: str) -> str:
        """Return the shown name of a resource ID."""
        label = self.labels.get(resource_id)
        return resource_id if label is None else label.name

    def kind(self, resource_id: str) -> ResourceKind | None:
        label = self.labels.get(resource_id)
        return None if label is None else label.kind

    def find_participant(self, text: str) -> ParticipantId | None:
        """Return the participant that a name or ID names, or None."""
        found = self.by_participant.get(text)
        if found is not None:
            return found
        try:
            return self.by_participant.get(str(UUID(text)))
        except ValueError:
            return None

    def find_resource(
        self, text: str, kinds: frozenset[ResourceKind] | None = None
    ) -> str | None:
        """Return the visible resource that a name names, or None.

        Raise `Ambiguous` when the name matches visible resources of more
        than one allowed kind.
        """
        matches = [
            resource_id
            for resource_id in self.visible.get(text, ())
            if kinds is None or self.labels[resource_id].kind in kinds
        ]
        if len(matches) > 1:
            raise Ambiguous(text)
        return matches[0] if matches else None


type _Tables = tuple[
    Mapping[ParticipantId, str], Mapping[str, ParticipantId], Mapping[str, str]
]
# The participant tables of recent specs. A run builds one view for each
# participant and round, and these tables depend only on the spec. Each
# entry keeps its spec, so the spec's identity names it while it is cached.
# The cache stays outside the spec: a spec holds only its declared fields.
_TABLES: dict[int, tuple[ExecutionSpec, _Tables]] = {}
_TABLES_LIMIT = 4


def _participant_tables(spec: ExecutionSpec) -> _Tables:
    """Return shown names by ID, IDs by name or ID text, and names by ID text."""
    cached = _TABLES.get(id(spec))
    if cached is not None and cached[0] is spec:
        return cached[1]
    shown: dict[ParticipantId, str] = {}
    lookup: dict[str, ParticipantId] = {}
    by_id: dict[str, str] = {}
    names = spec.view.identity_view is IdentityView.NAMES
    for item in spec.participants:
        identity = str(item.participant_id)
        label = item.name if names else identity
        shown[item.participant_id] = label
        lookup[identity] = item.participant_id
        lookup[item.name] = item.participant_id
        by_id[identity] = label
    tables: _Tables = (
        MappingProxyType(shown),
        MappingProxyType(lookup),
        MappingProxyType(by_id),
    )
    if len(_TABLES) >= _TABLES_LIMIT:
        del _TABLES[next(iter(_TABLES))]
    _TABLES[id(spec)] = (spec, tables)
    return tables
