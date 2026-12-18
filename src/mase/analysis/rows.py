"""Define typed rows for verified run analysis tables."""

import importlib
from collections.abc import Callable
from dataclasses import asdict, dataclass, fields
from typing import Literal, cast

TABLE_VERSION = 7


@dataclass(frozen=True, slots=True)
class ParticipantRow:
    """Describe one participant in a run."""

    participant_id: str
    name: str
    mode: str
    model: str | None
    groups: tuple[str, ...]
    response_source: str | None = None


@dataclass(frozen=True, slots=True)
class ActivityRow:
    """Describe one interval when a participant was active."""

    participant_id: str
    participant: str
    started_round: int
    ended_round: int | None
    activation_id: str | None


@dataclass(frozen=True, slots=True)
class InterventionRow:
    """Describe one scheduled intervention recorded in verified events."""

    round: int
    sequence: int
    kind: Literal["participant.active", "context.reset", "access.change"]
    participant_id: str
    active: bool | None
    resource_id: str | None
    right: str | None
    replace_shown: bool | None
    shown: tuple[str, ...] | None


@dataclass(frozen=True, slots=True)
class RoundRow:
    """Describe one round and its recorded order."""

    round: int
    sequence: int
    order: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ActionRow:
    """Describe one attempted action or refused call."""

    round: int
    position: int
    participant_id: str
    participant: str
    action_id: str | None
    action: str
    target: str
    outcome: str
    reason: str | None
    version_before: int | None
    version_after: int | None
    sequence: int
    call_id: str | None = None


@dataclass(frozen=True, slots=True)
class MessageRow:
    """Describe one sent message and its audience."""

    round: int
    sequence: int
    channel: str
    sender_id: str
    sender: str
    recipients: tuple[str, ...]
    text: str
    message_label: str = ""


@dataclass(frozen=True, slots=True)
class DeliveryRow:
    """Describe one item delivered to a participant."""

    round: int
    sequence: int
    recipient_id: str
    recipient: str
    kind: str
    item: str
    version: int | None
    source_sequence: int | None


@dataclass(frozen=True, slots=True)
class DocumentRow:
    """Describe one document version and its change size."""

    document: str
    version: int
    round: int
    author: str | None
    action: str
    sequence: int
    lines_added: int
    lines_removed: int
    bytes: int
    sha256: str


@dataclass(frozen=True, slots=True)
class RecordRow:
    """Describe one record version and its value."""

    record: str
    version: int
    round: int
    author: str | None
    action: str
    sequence: int
    value: str


@dataclass(frozen=True, slots=True)
class DueRow:
    """Describe one due record write: the writer's write or its absence."""

    round: int
    record: str
    writer_id: str
    writer: str
    status: Literal["written", "missed"]
    sequence: int | None


@dataclass(frozen=True, slots=True)
class AccessRow:
    """Describe one change to a resource access row."""

    round: int
    sequence: int
    resource: str
    holder_id: str
    holder: str
    right: str
    from_status: str | None
    to_status: str
    grantor: str | None
    cause: str


@dataclass(frozen=True, slots=True)
class TurnRow:
    """Describe one participant turn and its measured usage."""

    round: int
    participant_id: str
    participant: str
    status: str
    ended: str
    steps: int
    reads: int
    actions_accepted: int
    actions_refused: int
    input_tokens: int
    output_tokens: int
    cost_nanodollars: int
    unresolved_charges: int
    latency_ms: float
    reply_text: str
    sequence: int
    unresolved_cost_nanodollars: int | None = None


@dataclass(frozen=True, slots=True)
class DispatchRow:
    """Describe one provider dispatch attempt."""

    dispatch_id: str
    round: int
    participant_id: str
    step: int
    attempt: int
    state: str
    input_tokens: int | None
    output_tokens: int | None
    cost_nanodollars: int | None
    reserved_cost_nanodollars: int
    duration_ms: float | None
    reason: str | None = None
    protocol_code: str | None = None
    protocol_path: str | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    reasoning_tokens: int | None = None
    response_source: str | None = None


@dataclass(frozen=True, slots=True)
class NoticeRow:
    """Describe a notice issuance and its recorded delivery, when present."""

    round: int
    sequence: int
    recipient_id: str
    notice: str
    fields_json: str
    delivered_round: int | None
    delivered_sequence: int | None


type TableRow = (
    ParticipantRow
    | ActivityRow
    | InterventionRow
    | RoundRow
    | ActionRow
    | MessageRow
    | DeliveryRow
    | DocumentRow
    | RecordRow
    | DueRow
    | AccessRow
    | TurnRow
    | DispatchRow
    | NoticeRow
)


@dataclass(frozen=True, slots=True)
class RunTables:
    """Hold typed table rows derived from a verified run.

    `table_version` is the table format of the files. Version 1 has no
    `records` rows and no dispatch `reason`, and its message `recipients`
    include the sender. Formats 1 and 2 have no dispatch response diagnostics.
    Formats 1 to 3 have no `due` rows. Formats 1 to 4 have no dispatch cache
    counts and no turn `unresolved_cost_nanodollars`. Formats 1 to 5 have no
    dispatch `reasoning_tokens`. Formats 1 to 6 omit `response_source`.
    `verification` names the check that the load ran:
    `"full"`, `"evidence"`, or `"files"`; see `load`.
    """

    world_digest: str
    accounting_digest: str | None
    participants: tuple[ParticipantRow, ...] = ()
    activity: tuple[ActivityRow, ...] = ()
    interventions: tuple[InterventionRow, ...] = ()
    rounds: tuple[RoundRow, ...] = ()
    actions: tuple[ActionRow, ...] = ()
    messages: tuple[MessageRow, ...] = ()
    deliveries: tuple[DeliveryRow, ...] = ()
    documents: tuple[DocumentRow, ...] = ()
    records: tuple[RecordRow, ...] = ()
    due: tuple[DueRow, ...] = ()
    access: tuple[AccessRow, ...] = ()
    turns: tuple[TurnRow, ...] = ()
    dispatches: tuple[DispatchRow, ...] = ()
    notices: tuple[NoticeRow, ...] = ()
    table_version: int = TABLE_VERSION
    verification: Literal["full", "evidence", "files"] = "full"

    def to_pandas(self) -> dict[str, object]:
        """Return one DataFrame for each table through the optional pandas."""
        constructor = dataframe_constructor()
        frames: dict[str, object] = {}
        for name, row_type in TABLE_TYPES.items():
            rows = cast(tuple[TableRow, ...], getattr(self, name))
            frames[name] = constructor(
                [asdict(row) for row in rows],
                columns=[item.name for item in fields(row_type)],
            )
        return frames


def dataframe_constructor() -> Callable[..., object]:
    try:
        return cast(Callable[..., object], importlib.import_module("pandas").DataFrame)
    except ModuleNotFoundError as exc:
        raise ImportError(
            "Install pandas in the research project to use DataFrames"
        ) from exc


TABLE_TYPES: dict[str, type[TableRow]] = {
    "participants": ParticipantRow,
    "activity": ActivityRow,
    "interventions": InterventionRow,
    "rounds": RoundRow,
    "actions": ActionRow,
    "messages": MessageRow,
    "deliveries": DeliveryRow,
    "documents": DocumentRow,
    "records": RecordRow,
    "due": DueRow,
    "access": AccessRow,
    "turns": TurnRow,
    "dispatches": DispatchRow,
    "notices": NoticeRow,
}

# The tables and the columns that each table format added. A reader of an
# older format leaves out what later formats added.
TABLES_ADDED: dict[int, frozenset[str]] = {
    2: frozenset({"records"}),
    4: frozenset({"due"}),
}
COLUMNS_ADDED: dict[int, dict[str, frozenset[str]]] = {
    2: {
        "dispatches": frozenset({"reason"}),
        "messages": frozenset({"message_label"}),
    },
    3: {"dispatches": frozenset({"protocol_code", "protocol_path"})},
    5: {
        "dispatches": frozenset({"cache_read_tokens", "cache_write_tokens"}),
        "turns": frozenset({"unresolved_cost_nanodollars"}),
    },
    6: {"dispatches": frozenset({"reasoning_tokens"})},
    7: {
        "participants": frozenset({"response_source"}),
        "dispatches": frozenset({"response_source"}),
    },
}
