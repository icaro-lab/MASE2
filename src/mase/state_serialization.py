"""Read and encode stored world values for transitions and evidence export."""

import sqlite3

from mase.encoding import JsonValue, canonical_bytes, load_stored
from mase.schemas import ExecutionSpec
from mase.storage import StoreUnavailable


def stored_json(value: object) -> JsonValue:
    if not isinstance(value, bytes):
        raise StoreUnavailable("Stored JSON must use bytes.")
    return load_stored(value)


def stored_object(value: JsonValue) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise StoreUnavailable("Stored value must be an object.")
    return value


def read_metadata(
    connection: sqlite3.Connection, key: str, *, required: bool = True
) -> JsonValue:
    """Read metadata and return None for an optional absent key."""
    row = connection.execute(
        "SELECT value FROM metadata WHERE key=?", (key,)
    ).fetchone()
    if row is None:
        if required:
            raise StoreUnavailable(f"Missing execution field: {key}")
        return None
    return stored_json(row[0])


def write_metadata(connection: sqlite3.Connection, key: str, value: JsonValue) -> None:
    connection.execute(
        "INSERT INTO metadata VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, canonical_bytes(value)),
    )


def read_specification(connection: sqlite3.Connection) -> ExecutionSpec:
    row = connection.execute("SELECT value FROM metadata WHERE key='spec'").fetchone()
    if row is None:
        raise StoreUnavailable("Required execution specification is absent.")
    stored_json(row[0])
    return ExecutionSpec.model_validate_json(row[0])
