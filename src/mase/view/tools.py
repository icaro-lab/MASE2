"""Generate each participant's stable tool set and decode tool calls.

The tool set comes from the action registry and the custom actions. It holds
every action that the participant could ever be allowed under the spec
ceilings and factories, plus the two read tools. In the "possible" and
"world" modes it does not change during a run, so the request prefix stays
cacheable. In the "current" mode, `step_tools` offers a subset that can
change between requests. Current rights appear in the view. A call outside
the current rights is refused by the world rules.

A tool call names resources and participants by the names in the view. The
decoder turns a call into an `Action`, a `Read`, or a `Refusal`.

Tool names, parameter names and the MASE words in descriptions follow
`view.words`. The decoder maps a shown tool name and shown parameter names
back to the MASE names before it decodes a call, so actions keep the MASE
names. A refusal detail names the parameters as the model sees them.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from uuid import uuid5

from pydantic import BaseModel, ValidationError

from mase.authoring_errors import AuthoringError, AuthoringReason
from mase.encoding import JsonValue, canonical_bytes, parse_json
from mase.schema_types import ActionId, ParticipantId
from mase.schemas import Action, ExecutionSpec
from mase.view.model import ACTION_NAMESPACE, View, view_words
from mase.view.names import Ambiguous, Names
from mase.view.words import PLAIN, ViewWord, Words
from mase.world.access import expand
from mase.world.actions import (
    ACCESS_TARGETS,
    BUILTIN,
    CustomAction,
    SendMessageArguments,
    SetRecordArguments,
)
from mase.world.availability import potential_access, world_access
from mase.world.content_schema import mismatch
from mase.world.effects import ChannelSettings, WriteCheck
from mase.world.resources import MEDIA_TYPES, ChannelFactory, ChannelSpec, ResourceKind
from mase.world.state import StateView

TOOLS_FORMAT = "tools"
MAX_CALL_BYTES = 4 * 1024 * 1024

# A word in braces in a MASE description is a MASE word; see `Words.text`.
# `%s` is the kind of item that the tool names: a record, a document, a
# channel or a factory.
_TARGET = "The name of the %s, as your {update} shows it."
_VERSION = (
    "The version shown in your {update} or read result. Supply a JSON "
    "integer, such as 0. Use null only when no version is shown."
)
_EITHER = "Supply exactly one of {text} or {body}."
_PARTICIPANT: JsonValue = {"type": "string", "description": "Name of a participant."}
_RIGHTS: JsonValue = {
    "type": "array",
    "items": {"type": "string"},
    "description": "Rights, for example read, write, share.",
}

_BUILTIN_PROPERTIES: dict[str, dict[str, JsonValue]] = {
    "set_record": {
        "value": {"description": "The new value. Any JSON value is permitted."}
    },
    "create_document": {
        "name": {"type": "string", "description": "File name, for example plan.md."},
        "text": {"type": "string"},
        "media_type": {
            "type": ["string", "null"],
            "enum": [*sorted(MEDIA_TYPES), None],
        },
    },
    "write_document": {"text": {"type": "string"}},
    "append_document": {"text": {"type": "string"}},
    "edit_document": {
        "old_text": {
            "type": "string",
            "description": "Exact text to replace. It must occur once.",
        },
        "new_text": {"type": "string"},
    },
    "send_message": {
        "text": {
            "type": ["string", "null"],
            "description": f"Plain message text. {_EITHER}",
        },
        "body": {
            "type": ["object", "null"],
            "description": f"Structured message as a JSON object. {_EITHER}",
        },
    },
    "create_channel": {
        "name": {"type": "string"},
        "invite": {"type": "array", "items": {"type": "string"}},
        "lifetime_rounds": {"type": ["integer", "null"], "minimum": 1},
    },
    "invite": {"participant": _PARTICIPANT},
    "respond_invitation": {
        "accept": {"type": "boolean"},
        "participant": {
            "type": ["string", "null"],
            "description": (
                "Name the requester when you manage join requests as owner or share holder. "
                "Omit when answering your own invitation."
            ),
        },
    },
    "join_channel": {},
    "leave_channel": {},
    "remove_member": {"participant": _PARTICIPANT},
    "close_channel": {},
    "share": {"participant": _PARTICIPANT, "rights": _RIGHTS},
    "revoke": {"participant": _PARTICIPANT, "rights": _RIGHTS},
    "activate_worker": {
        "worker": _PARTICIPANT,
        "lifetime_rounds": {"type": "integer"},
        "documents": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "document": {"type": "string"},
                    "version": {"type": "integer"},
                },
                "required": ["document", "version"],
                "additionalProperties": False,
            },
        },
    },
}
_REQUIRED: dict[str, tuple[str, ...]] = {
    "set_record": ("value",),
    "create_document": ("name", "text"),
    "write_document": ("text",),
    "append_document": ("text",),
    "edit_document": ("old_text", "new_text"),
    "send_message": (),
    "create_channel": ("name",),
    "invite": ("participant",),
    "respond_invitation": ("accept",),
    "remove_member": ("participant",),
    "share": ("participant", "rights"),
    "revoke": ("participant", "rights"),
    "activate_worker": ("worker", "lifetime_rounds"),
}
READ_DEFINITIONS: dict[str, tuple[ResourceKind, str]] = {
    "read_document": (
        ResourceKind.DOCUMENT,
        "Read a document that your {update} lists without its full text.",
    ),
    "read_record": (
        ResourceKind.RECORD,
        "Read a record that your {update} lists by name only.",
    ),
}
_FACTORY_TARGET = " {target} is the name of a factory in your {update}."


@dataclass(frozen=True, slots=True)
class Read:
    call_id: str
    tool: str
    resource_id: str


@dataclass(frozen=True, slots=True)
class Refusal:
    """Hold a refused call, its reason code, and an optional detail.

    The detail names schema fields only, for example `missing: target`. It
    never quotes the call's values.
    """

    call_id: str
    tool: str
    reason: str
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class Proposal:
    call_id: str
    tool: str
    action: Action


type Decoded = Read | Refusal | Proposal


_KIND_WORDS: dict[ResourceKind, ViewWord] = {
    ResourceKind.RECORD: "record",
    ResourceKind.DOCUMENT: "document",
    ResourceKind.CHANNEL: "channel",
    ResourceKind.FACTORY: "factory",
}


def _target_noun(kind: ResourceKind | None, words: Words) -> str:
    """Return the shown word for the kind of item that a tool names.

    `None` is for `share` and `revoke`, which take each kind that has rights.
    """
    if kind is None:
        return f"{words('record')}, {words('document')} or {words('channel')}"
    return words(_KIND_WORDS[kind])


def _schema(
    properties: Mapping[str, JsonValue],
    required: Sequence[str],
    *,
    versioned: bool,
    kind: ResourceKind | None,
    words: Words = PLAIN,
) -> dict[str, JsonValue]:
    """Return tool parameters with shown parameter names.

    Only the names of the parameters change. A schema that a project
    declared, such as a record's value schema, keeps its text. `kind` is the
    kind of item that the tool names in its target.
    """
    w = words
    merged: dict[str, JsonValue] = {
        w("target"): {
            "type": "string",
            "description": w.text(_TARGET % _target_noun(kind, w)),
        }
    }
    if versioned:
        merged[w("expected_version")] = {
            "anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}],
            "description": w.text(_VERSION),
        }
    merged.update({w(name): value for name, value in properties.items()})
    return {
        "type": "object",
        "properties": merged,
        "required": [
            w("target"),
            *map(w, required),
            *([w("expected_version")] if versioned else []),
        ],
        "additionalProperties": False,
    }


# Every supported provider accepts this subset of JSON Schema in tool
# parameters. Some providers reject a combinator at the top of the parameters,
# and some reject a property without a type.
_COMBINATORS = ("oneOf", "anyOf", "allOf", "not", "if")
_TYPE_KEYS = ("type", "enum", "const", "$ref", "anyOf", "oneOf", "allOf")
# Built-in properties that take any JSON value by design.
_ANY_JSON = frozenset({"value"})


def portable_schema_errors(
    schema: JsonValue, *, any_json: frozenset[str] = frozenset(), path: str = ""
) -> list[str]:
    """Return the paths in a tool parameter schema outside the portable subset.

    The schema must be an object schema without a top-level combinator. Each
    property needs type information, except the names in `any_json`. Nested
    object properties follow the same rules. An empty list means the schema
    is portable.
    """
    where = path or "parameters"
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return [f"{where}: not an object schema"]
    errors = [f"{where}: {key}" for key in _COMBINATORS if key in schema]
    properties = schema.get("properties", {})
    if not isinstance(properties, dict):
        return [*errors, f"{where}: properties"]
    for name, value in properties.items():
        inner = f"{path}.{name}" if path else name
        if not isinstance(value, dict) or not any(key in value for key in _TYPE_KEYS):
            if name not in any_json:
                errors.append(f"{inner}: no type")
        elif value.get("type") == "object" and "properties" in value:
            errors.extend(portable_schema_errors(value, path=inner))
    return errors


def _custom_parameters(
    custom: CustomAction, words: Words = PLAIN, *, bound: bool = False
) -> dict[str, JsonValue]:
    """Return the parameters of a custom action's tool.

    The tool takes the declared arguments beside the target and the expected
    version, in one object. The declared arguments keep their names, and the
    `$defs` of their schema move to the root, where their references point.
    `check_custom_actions` refuses an argument with the shown name of the
    target or of the expected version.
    """
    declared = custom.schema()
    if bound:
        # Pydantic omits required when all fields are optional.
        declared.setdefault("required", [])
        return declared
    properties = declared.get("properties", {})
    required = declared.get("required", [])
    assert isinstance(properties, dict) and isinstance(required, list)
    schema = _schema({}, (), versioned=True, kind=ResourceKind.RECORD, words=words)
    shown, shown_required = schema["properties"], schema["required"]
    assert isinstance(shown, dict) and isinstance(shown_required, list)
    if set(properties) & set(shown):
        raise ValueError(f"{custom.name} declares an argument with a reserved name")
    shown.update(properties)
    # The target comes first and the expected version last, as in each tool.
    schema["required"] = [shown_required[0], *required, *shown_required[1:]]
    if "$defs" in declared:
        schema["$defs"] = declared["$defs"]
    return schema


def reserved_parameters(words: Words = PLAIN) -> frozenset[str]:
    """Return the shown names that a custom action cannot give to an argument."""
    return frozenset({words("target"), words("expected_version")})


def custom_schema_errors(custom: CustomAction) -> list[str]:
    """Return the non-portable paths of a custom action's tool parameters."""
    return portable_schema_errors(_custom_parameters(custom))


def _described(value: JsonValue, words: Words) -> JsonValue:
    """Return a built-in property with its description as the model reads it."""
    if not isinstance(value, dict):
        return value
    shown = dict(value)
    description = shown.get("description")
    if isinstance(description, str):
        shown["description"] = words.text(description)
    if shown.get("type") == "array" and isinstance(items := shown.get("items"), dict):
        properties = items.get("properties")
        required = items.get("required")
        if isinstance(properties, dict) and isinstance(required, list):
            shown["items"] = {
                **items,
                "properties": {words(key): item for key, item in properties.items()},
                "required": [words(str(key)) for key in required],
            }
    return shown


def _builtin_schema(
    name: str, *, versioned: bool, words: Words = PLAIN
) -> dict[str, JsonValue]:
    return _schema(
        {
            key: _described(value, words)
            for key, value in _BUILTIN_PROPERTIES[name].items()
        },
        _REQUIRED.get(name, ()),
        versioned=versioned,
        kind=None if name in {"share", "revoke"} else BUILTIN[name].target,
        words=words,
    )


def _message_channels(
    spec: ExecutionSpec, participant: ParticipantId | None
) -> tuple[ChannelSpec | ChannelFactory, ...]:
    """Return the channels that determine the message schema for this tool."""
    channels: list[ChannelSpec | ChannelFactory] = []
    ceilings = spec.declared_ceilings()
    index = spec.participant_index()
    for channel in spec.channels:
        if participant is None or (participant, "write") in ceilings.get(
            channel.channel_id, frozenset()
        ):
            channels.append(channel)
    for factory in spec.factories:
        if not isinstance(factory, ChannelFactory):
            continue
        members = set(index.resolve(factory.allowed_members))
        creators = {
            holder
            for holder, right in expand(index, factory.access)
            if right == "create" and holder in members
        }
        if participant is None or (
            creators
            and (
                participant in creators
                or (participant in members and "write" in factory.member_rights)
            )
        ):
            channels.append(factory)
    return tuple(channels)


def message_forms(
    spec: ExecutionSpec, participant: ParticipantId | None = None
) -> frozenset[str]:
    """Return the message forms in the participant's potential write access.

    A None participant selects all declared and creatable channels.
    """
    return frozenset(item.message_form for item in _message_channels(spec, participant))


def _shared(schemas: Iterable[JsonValue]) -> JsonValue:
    """Return the common content schema, or None if the schemas differ."""
    distinct = {canonical_bytes(item): item for item in schemas}
    if len(distinct) != 1:
        return None
    return next(iter(distinct.values()))


def body_shape(
    spec: ExecutionSpec, participant: ParticipantId | None = None
) -> JsonValue:
    """Return the common body schema within potential message write access."""
    return _shared(
        item.body_schema
        for item in _message_channels(spec, participant)
        if item.message_form != "text"
    )


def value_shapes(
    spec: ExecutionSpec, participant: ParticipantId
) -> tuple[JsonValue, ...]:
    """Return the distinct value schemas of the records the participant may write.

    The schemas keep the order of the records in the spec. The result is
    empty when no record is writable or a writable record declares no schema,
    because then no schema describes every permitted value.
    """
    ceilings = spec.declared_ceilings()
    schemas = [
        item.value_schema
        for item in spec.records
        if (participant, "write") in ceilings.get(item.record_id, frozenset())
    ]
    if any(item is None for item in schemas):
        return ()
    return tuple({canonical_bytes(item): item for item in schemas}.values())


def _send_schema(
    forms: frozenset[str], body: JsonValue, words: Words = PLAIN
) -> dict[str, JsonValue]:
    """Return `send_message` parameters that offer only the forms in use.

    A body schema that all body channels share becomes the body's shape.
    """
    shape: dict[str, JsonValue] = (
        {"type": "object"} if not isinstance(body, dict) else dict(body)
    )
    shape["description"] = "Message as a JSON object."
    if forms == frozenset({"body"}):
        return _schema(
            {"body": shape},
            ("body",),
            versioned=False,
            kind=ResourceKind.CHANNEL,
            words=words,
        )
    if forms <= {"text"}:
        return _schema(
            {"text": {"type": "string", "description": "Message text."}},
            ("text",),
            versioned=False,
            kind=ResourceKind.CHANNEL,
            words=words,
        )
    if body is None:
        return _builtin_schema("send_message", versioned=False, words=words)
    either = words.text(_EITHER)
    empty: JsonValue = {"type": "null"}
    return _schema(
        {
            "text": {
                "type": ["string", "null"],
                "description": f"Plain message text. {either}",
            },
            "body": {"anyOf": [shape, empty], "description": f"Message body. {either}"},
        },
        (),
        versioned=False,
        kind=ResourceKind.CHANNEL,
        words=words,
    )


def _set_schema(
    values: Sequence[JsonValue], words: Words = PLAIN
) -> dict[str, JsonValue]:
    """Return `set_record` parameters that show the writable value schemas.

    One shared schema becomes the shape. Several schemas become alternatives,
    so that a model sees each record's shape instead of an untyped value.
    """
    shapes = [item for item in values if isinstance(item, dict)]
    if not shapes or len(shapes) != len(values):
        return _builtin_schema("set_record", versioned=True, words=words)
    if len(shapes) == 1:
        shape: dict[str, JsonValue] = dict(shapes[0])
        shape["description"] = "The new value of the record. It must match this schema."
    else:
        shape = {
            "anyOf": list(values),
            "description": (
                "The new value. It must match the schema of the record that you name."
            ),
        }
    return _schema(
        {"value": shape},
        ("value",),
        versioned=True,
        kind=ResourceKind.RECORD,
        words=words,
    )


def strict_schema_errors(schema: JsonValue, path: str = "parameters") -> list[str]:
    """Return the paths where a schema breaks the providers' strict rules.

    Strict decoding needs every value to have a type, every object to list
    all its properties as required and to forbid other properties, and no
    defaults.
    """
    if isinstance(schema, list):
        return [
            error
            for index, item in enumerate(schema)
            for error in strict_schema_errors(item, f"{path}[{index}]")
        ]
    if not isinstance(schema, dict):
        return []
    errors: list[str] = []
    if not any(key in schema for key in _TYPE_KEYS):
        errors.append(f"{path}: no type")
    if "default" in schema:
        errors.append(f"{path}: default")
    properties = schema.get("properties")
    if schema.get("type") == "object" or isinstance(properties, dict):
        names: set[str] = (
            {str(name) for name in properties}
            if isinstance(properties, dict)
            else set()
        )
        required = schema.get("required", [])
        if not isinstance(required, list) or set(map(str, required)) != names:
            errors.append(f"{path}: not every field is required")
        if schema.get("additionalProperties") is not False:
            errors.append(f"{path}: extra fields are allowed")
    for key, value in schema.items():
        if key == "properties" and isinstance(value, dict):
            for name, item in value.items():
                errors.extend(strict_schema_errors(item, f"{path}.{name}"))
        elif key in {"items", "anyOf"}:
            errors.extend(strict_schema_errors(value, f"{path}.{key}"))
        elif key == "$defs" and isinstance(value, dict):
            for name, item in value.items():
                errors.extend(strict_schema_errors(item, f"{path}.$defs.{name}"))
    return errors


def check_custom_schemas(customs: Iterable[CustomAction]) -> None:
    """Raise `AuthoringError` for a custom action whose tool is not portable."""
    for custom in customs:
        errors = custom_schema_errors(custom)
        if errors:
            raise AuthoringError(
                AuthoringReason.PORTABLE_SCHEMA, f"{custom.name} {errors[0]}"
            )


if any(
    portable_schema_errors(_builtin_schema(name, versioned=True), any_json=_ANY_JSON)
    for name in _BUILTIN_PROPERTIES
):
    raise RuntimeError("A built-in tool schema is outside the portable subset.")


def _tool(name: str, description: str, parameters: JsonValue) -> dict[str, JsonValue]:
    return {
        "type": "function",
        "name": name,
        "description": description,
        "parameters": parameters,
        "strict": False,
    }


@dataclass(frozen=True, slots=True)
class ToolSet:
    """Hold one participant's tool definitions and the MASE name of each.

    A definition holds the shown name of its tool. `codes` holds the MASE
    name of each definition, in the same order.
    """

    definitions: tuple[dict[str, JsonValue], ...]
    codes: tuple[str, ...]
    # Per-request (action, shown record name, version). Never cached on the
    # participant or carried over to a later turn.
    bindings: tuple[tuple[str, str, int], ...] = ()

    @property
    def names(self) -> frozenset[str]:
        """Return the MASE names of the tools."""
        return frozenset(self.codes)

    @property
    def json(self) -> list[JsonValue]:
        return list(self.definitions)

    def definition(self, code: str) -> dict[str, JsonValue]:
        """Return the definition of the tool with the MASE name `code`."""
        return self.definitions[self.codes.index(code)]

    @property
    def acts(self) -> bool:
        """Return whether the set offers an action, not only read tools."""
        return any(name not in READ_DEFINITIONS for name in self.names)


def tool_set(
    spec: ExecutionSpec,
    customs: Sequence[CustomAction],
    participant: ParticipantId,
) -> ToolSet:
    """Return the participant's stable tool set in a fixed order.

    Raise `AuthoringError` when a custom action's tool is not portable.
    """
    check_custom_schemas(customs)
    access = potential_access(spec, participant)
    world = world_access(spec)
    broad = spec.view.tools == "world"
    w = view_words(spec)
    definitions: list[dict[str, JsonValue]] = []
    names: list[str] = []
    for name, (kind, description) in READ_DEFINITIONS.items():
        if any(
            item.kind is kind and (broad or "read" in item.rights)
            for item in (world if broad else access)
        ):
            names.append(name)
            definitions.append(
                _tool(
                    w.tool(name),
                    w.text(description),
                    _schema({}, (), versioned=False, kind=kind, words=w),
                )
            )
    for name, definition in BUILTIN.items():
        if not (
            any(
                (
                    item.kind in ACCESS_TARGETS
                    if name in {"share", "revoke"}
                    else item.kind is definition.target
                )
                and (
                    definition.factory_kind is None
                    or item.factory_kind == definition.factory_kind
                )
                for item in world
            )
            if broad
            else any(item.allows(definition) for item in access)
        ):
            continue
        description = w.text(definition.description)
        if definition.target is ResourceKind.FACTORY:
            description += w.text(_FACTORY_TARGET)
        if name == "send_message":
            schema_actor = None if broad else participant
            parameters = _send_schema(
                message_forms(spec, schema_actor), body_shape(spec, schema_actor), w
            )
        elif name == "set_record":
            parameters = _set_schema(value_shapes(spec, participant), w)
        else:
            parameters = _builtin_schema(name, versioned=definition.versioned, words=w)
        names.append(name)
        definitions.append(_tool(w.tool(name), description, parameters))
    for custom in sorted(customs, key=lambda item: item.name):
        if not any(
            item.kind is ResourceKind.RECORD and (broad or custom.name in item.rights)
            for item in (world if broad else access)
        ):
            continue
        names.append(custom.name)
        definitions.append(
            _tool(
                custom.name,
                custom.description,
                _custom_parameters(custom, w, bound=spec.view.bind_custom_targets),
            )
        )
    shown = [str(item["name"]) for item in definitions]
    if len(set(names)) != len(names) or len(set(shown)) != len(shown):
        raise ValueError("Tool names must be unique")
    if spec.view.strict:
        # The provider enforces each schema that meets its strict rules.
        definitions = [
            {**item, "strict": not strict_schema_errors(item["parameters"])}
            for item in definitions
        ]
    return ToolSet(tuple(definitions), tuple(names))


def _ordered_enums(
    definition: dict[str, JsonValue], view: View, key: str
) -> dict[str, JsonValue]:
    """Copy the request schema. Visible values can reorder but never add choices."""
    schema = definition["parameters"]
    assert isinstance(schema, dict)
    props = schema["properties"]
    assert isinstance(props, dict)
    fields = dict(props)
    for name, field in props.items():
        if (
            not isinstance(field, dict)
            or field.get("type") != "string"
            or "enum" not in field
        ):
            continue
        choices = field["enum"]
        if not isinstance(choices, list) or not all(
            isinstance(v, str) for v in choices
        ):
            raise ValueError("Expected a string enum")
        sources = [
            r.value[key]
            for r in view.records
            if isinstance(r.value, dict) and key in r.value
        ]
        if len(sources) != 1 or not isinstance(sources[0], list):
            raise ValueError("Expected one visible list for enum ordering")
        order = sources[0]
        if (
            not order
            or not all(isinstance(v, str) and v in choices for v in order)
            or len(set(order)) != len(order)
        ):
            raise ValueError("Expected distinct visible members of the declared enum")
        fields[name] = {
            **field,
            "enum": [*order, *(v for v in choices if v not in order)],
        }
    return {**definition, "parameters": {**schema, "properties": fields}}


def step_tools(
    spec: ExecutionSpec, stable: ToolSet, view: View, *, spent: bool
) -> ToolSet:
    """Return the tools of one request.

    With `view.tools="current"`, a request offers only what the participant
    can use now: the actions its update lists, until `spent` says that its
    action allowance for the round is used, and a read tool only when
    something readable is not shown in full. The tools keep the names, order,
    and schemas of the stable set, subject to optional per-view enum ordering.
    Other modes return the stable set.
    """
    if spec.view.tools != "current":
        return stable
    shown = {item.resource_id for item in (*view.documents, *view.records)}
    allowed: set[str] = set()
    for item in view.permissions:
        for name in view.available_actions.get(item.resource_id, ()):
            if name in READ_DEFINITIONS:
                if item.resource_id not in shown:
                    allowed.add(name)
            elif not spent:
                allowed.add(name)
    if any(item.text is None for item in (*view.documents, *view.inherited)):
        allowed.add("read_document")
    kept = [
        (item, code)
        for item, code in zip(stable.definitions, stable.codes, strict=True)
        if code in allowed
    ]
    bindings: list[tuple[str, str, int]] = []
    if spec.view.bind_custom_targets:
        for index, (item, code) in enumerate(kept):
            if code in BUILTIN or code in READ_DEFINITIONS:
                continue
            targets = {
                key
                for key, actions in view.available_actions.items()
                if code in actions
            }
            records = [r for r in view.records if r.resource_id in targets]
            if len(targets) != 1 or len(records) != 1:
                raise ValueError(f"{code} requires one visible current target")
            bindings.append((code, records[0].name, records[0].version))
            if spec.view.order_custom_enums_by is not None:
                kept[index] = (
                    _ordered_enums(item, view, spec.view.order_custom_enums_by),
                    code,
                )
    return ToolSet(
        tuple(item for item, _ in kept),
        tuple(code for _, code in kept),
        tuple(bindings),
    )


def _target_kinds(
    tool: str, customs: Mapping[str, CustomAction]
) -> frozenset[ResourceKind]:
    if tool in READ_DEFINITIONS:
        return frozenset({READ_DEFINITIONS[tool][0]})
    if tool in {"share", "revoke"}:
        return ACCESS_TARGETS
    if tool in customs:
        return frozenset({ResourceKind.RECORD})
    return frozenset({BUILTIN[tool].target})


def call_action_id(
    participant: ParticipantId, round_number: int, call_id: str
) -> ActionId:
    """Return the action ID of a tool call. It is stable on resume."""
    return ActionId(
        uuid5(ACTION_NAMESPACE, f"{participant}:{round_number}:call:{call_id}")
    )


class _Refused(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _fields(kind: str, names: Iterable[str]) -> str:
    return f"{kind}: {', '.join(sorted(str(name) for name in names))}"


def _invalid_fields(
    error: ValidationError,
    model: type[BaseModel],
    shown: Callable[[str], str],
) -> str | None:
    """Name the declared fields that failed validation, or return None.

    Only top-level field names of the model appear, with the names that the
    model sees (`shown`). Dictionary keys and list positions inside a value
    can come from the call, so they are left out.
    """
    names = {
        shown(str(item["loc"][0]))
        for item in error.errors()
        if item["loc"] and item["loc"][0] in model.model_fields
    }
    return _fields("invalid", names) if names else None


def _participant(names: Names, value: JsonValue) -> str:
    if not isinstance(value, str):
        raise _Refused("invalid_arguments")
    found = names.find_participant(value)
    if found is None:
        raise _Refused("unknown_participant")
    return str(found)


def _arguments(
    tool: str, raw: dict[str, JsonValue], names: Names, words: Words
) -> dict[str, JsonValue]:
    arguments = dict(raw)
    for key in ("participant", "worker"):
        if key in arguments and arguments[key] is not None:
            arguments[key] = _participant(names, arguments[key])
        elif key in arguments:
            del arguments[key]
    if "invite" in arguments:
        invite = arguments["invite"]
        if not isinstance(invite, list):
            raise _Refused("invalid_arguments")
        arguments["invite"] = [_participant(names, item) for item in invite]
    if tool == "activate_worker" and "documents" in arguments:
        pins = arguments["documents"]
        if not isinstance(pins, list):
            raise _Refused("invalid_arguments")
        converted: list[JsonValue] = []
        document_key, version_key = words("document"), words("version")
        for pin in pins:
            if (
                not isinstance(pin, dict)
                or set(pin) != {document_key, version_key}
                or not isinstance(pin.get(document_key), str)
            ):
                raise _Refused("invalid_arguments")
            document = names.find_resource(
                str(pin[document_key]), frozenset({ResourceKind.DOCUMENT})
            )
            if document is None:
                raise _Refused("no_permission")
            converted.append({"document_id": document, "version": pin.get(version_key)})
        arguments["documents"] = converted
    return arguments


def decode_call(
    *,
    spec: ExecutionSpec,
    customs: Mapping[str, CustomAction],
    tools: ToolSet,
    names: Names,
    participant: ParticipantId,
    round_number: int,
    call_id: str,
    tool: str,
    arguments_text: str,
    validate_custom_arguments: bool = True,
) -> Decoded:
    """Decode one function call without raising for model mistakes.

    `tool` is the name that the model sent. A decoded call holds the MASE
    name of its tool; a call of a name that the participant is not offered
    keeps the name that the model sent. Offline replay can omit project
    argument validators, which are trusted Python code. It still checks call
    structure, names, identity, and raw values.
    """
    w = view_words(spec)
    code = w.tool_code(tool)
    if code not in tools.names or w.tool(code) != tool:
        return Refusal(call_id, code, "unknown_tool")
    tool = code
    try:
        parsed = parse_json(arguments_text.encode(), max_bytes=MAX_CALL_BYTES)
    except ValueError:
        return Refusal(call_id, tool, "invalid_arguments", "not a JSON object")
    if not isinstance(parsed, dict):
        return Refusal(call_id, tool, "invalid_arguments", "not a JSON object")
    raw: dict[str, JsonValue] = parsed
    schema = tools.definition(tool)["parameters"]
    assert isinstance(schema, dict)
    properties, required = schema["properties"], schema["required"]
    assert isinstance(properties, dict) and isinstance(required, list)
    missing = [str(key) for key in required if str(key) not in raw]
    if missing:
        return Refusal(call_id, tool, "invalid_arguments", _fields("missing", missing))
    unexpected = set(raw) - set(properties)
    if unexpected:
        return Refusal(
            call_id, tool, "invalid_arguments", _fields("unexpected", unexpected)
        )
    target_key, version_key = w("target"), w("expected_version")
    if spec.view.bind_custom_targets and tool in customs:
        # Validate the model fields before adding either bound parameter.
        bound = [
            (name, version) for code, name, version in tools.bindings if code == tool
        ]
        if len(bound) != 1:
            return Refusal(call_id, tool, "no_permission")
        raw[target_key], raw[version_key] = bound[0]
    if not isinstance(raw[target_key], str):
        return Refusal(call_id, tool, "invalid_arguments", f"invalid: {target_key}")
    try:
        target = names.find_resource(str(raw[target_key]), _target_kinds(tool, customs))
    except Ambiguous:
        return Refusal(call_id, tool, "ambiguous_target")
    if target is None:
        # A visible resource of another kind reveals nothing new, so say so.
        # Unknown and hidden names both stay `no_permission`.
        visible = str(raw[target_key]) in names.visible
        return Refusal(call_id, tool, "wrong_target" if visible else "no_permission")
    if tool in READ_DEFINITIONS:
        return Read(call_id, tool, target)
    version = raw.get(version_key)
    if version is not None and (type(version) is not int or version < 0):
        return Refusal(call_id, tool, "invalid_arguments", f"invalid: {version_key}")
    # Every remaining key is a parameter of the schema. A built-in parameter
    # has a MASE name. An argument of a custom action keeps its declared name.
    codes = (
        {} if tool in customs else {w(name): name for name in _BUILTIN_PROPERTIES[tool]}
    )
    fields = {
        codes.get(key, key): value
        for key, value in raw.items()
        if key not in {target_key, version_key}
    }
    shown: Callable[[str], str] = w
    model: type[BaseModel] | None = None
    try:
        if tool in customs:
            arguments = fields
            model = customs[tool].arguments
            # The project names the fields of its own arguments.
            shown = str
        else:
            arguments = _arguments(tool, fields, names, w)
            model = BUILTIN[tool].arguments
        if tool not in customs or validate_custom_arguments:
            model.model_validate_json(canonical_bytes(arguments))
    except _Refused as refused:
        return Refusal(call_id, tool, refused.reason)
    except ValidationError as error:
        detail = None if model is None else _invalid_fields(error, model, shown)
        return Refusal(call_id, tool, "invalid_arguments", detail)
    except ValueError:
        return Refusal(call_id, tool, "invalid_arguments")
    return Proposal(
        call_id,
        tool,
        Action(
            execution_id=spec.execution_id,
            participant_id=participant,
            action_id=call_action_id(participant, round_number, call_id),
            name=tool,
            target=target,
            arguments=arguments,
            expected_version=version,
        ),
    )


# The world reasons that a call check can give, in the order of the checks.
CHECK_REASONS = frozenset(
    {
        "no_permission",
        "version_conflict",
        "size_limit",
        "invalid_value",
        "message_form",
        "invalid_body",
        "message_limit",
    }
)


@dataclass(frozen=True, slots=True)
class CheckRefusal:
    """Name why a call check refuses an action, with the facts that it may show."""

    reason: str
    detail: str | None = None


def check_call(
    view: View, state: StateView, spec: ExecutionSpec, action: Action
) -> CheckRefusal | None:
    """Return why the world would refuse `action` at the round's fixed state.

    The check uses only what the participant's view shows: the actions that
    it can use on each resource, the versions of the records and documents
    shown, the declared value and body shapes, and the size limits. `state`
    supplies only the declared settings of the target. Hidden content and
    the effects of other actions in the round are never checked, so the
    answer reveals nothing that the view does not show. The world still
    checks the action when it applies it.
    """
    if action.name not in view.available_actions.get(action.target, ()):
        return CheckRefusal("no_permission")
    resource = state.resource(action.target)
    if resource is None:
        return CheckRefusal("no_permission")
    shown = next(
        (
            item.version
            for item in (*view.records, *view.documents)
            if item.resource_id == action.target
        ),
        None,
    )
    if (
        shown is not None
        and resource.write_check is WriteCheck.VERSION
        and action.expected_version != shown
    ):
        return CheckRefusal("version_conflict", f"current version is {shown}")
    if action.name == "set_record":
        value = SetRecordArguments.model_validate_json(
            canonical_bytes(action.arguments)
        ).value
        if len(canonical_bytes(value)) > spec.limits.max_record_bytes:
            return CheckRefusal("size_limit")
        schema = next(
            (
                item.value_schema
                for item in spec.records
                if item.record_id == action.target
            ),
            None,
        )
        found = None if schema is None else mismatch(value, schema, view.words("value"))
        if found is not None:
            return CheckRefusal("invalid_value", found)
    elif action.name == "send_message":
        channel = state.channel(action.target) or ChannelSettings()
        message = SendMessageArguments.model_validate_json(
            canonical_bytes(action.arguments)
        )
        form = "text" if message.text is not None else "body"
        if channel.message_form not in {form, "any"}:
            return CheckRefusal("message_form")
        body = message.text if message.text is not None else message.body
        if form == "body" and channel.body_schema is not None:
            found = mismatch(body, channel.body_schema, view.words("body"))
            if found is not None:
                return CheckRefusal("invalid_body", found)
        if len(canonical_bytes(body)) > spec.limits.max_message_bytes:
            return CheckRefusal("message_limit")
    return None
