"""Read and write CSV tables within the size limits for a verified run."""

import csv
import hashlib
import io
import json
import math
import os
import re
import stat
import tempfile
import threading
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, fields
from functools import cache
from pathlib import Path
from typing import (
    Annotated,
    Any,
    BinaryIO,
    Literal,
    cast,
    get_args,
    get_origin,
    get_type_hints,
)

from pydantic import BeforeValidator, Field, TypeAdapter

from mase.analysis.rows import (
    COLUMNS_ADDED,
    TABLE_TYPES,
    TABLE_VERSION,
    TABLES_ADDED,
    AccessRow,
    ActionRow,
    ActivityRow,
    DeliveryRow,
    DispatchRow,
    DocumentRow,
    DueRow,
    InterventionRow,
    MessageRow,
    NoticeRow,
    ParticipantRow,
    RecordRow,
    RoundRow,
    RunTables,
    TableRow,
    TurnRow,
)
from mase.encoding import JsonValue, parse_json
from mase.run_artifacts import replace_file, replace_private, write_private
from mase.schema_types import MAX_SAFE_INTEGER, WireModel, integer_version

# One CSV line, and so the largest cell that a reader accepts.
MAX_ROW_BYTES = 64 * 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024
_CSV_LIMIT_LOCK = threading.RLock()
_INTEGER = re.compile(r"(?:0|-[1-9][0-9]*|[1-9][0-9]*)\Z")
type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type RowType = type[TableRow]


class TableFile(WireModel):
    """Describe one table file. Readers take their byte budget from the caller."""

    rows: Annotated[int, Field(ge=0, le=MAX_SAFE_INTEGER)]
    sha256: Digest
    bytes: Annotated[int, Field(ge=0, le=MAX_SAFE_INTEGER)]


class TableManifest(WireModel):
    """Bind each table file to its row count and digest.

    `table_version` names the table format. Readers accept every published
    version, so the tables of older runs stay readable.
    """

    schema_version: Annotated[Literal[1], BeforeValidator(integer_version)] = 1
    world_digest: Digest
    accounting_digest: Digest | None
    table_version: Annotated[
        Literal[1, 2, 3, 4, 5, 6, 7], BeforeValidator(integer_version)
    ]
    tables: dict[str, TableFile]


class TableIOError(ValueError):
    """Report an invalid table set without exposing a local path."""


def _fields(row_type: RowType) -> tuple[str, ...]:
    return tuple(item.name for item in fields(row_type))


def _table_names(version: int) -> tuple[str, ...]:
    """Return the tables of a table format version."""
    missing = {
        name
        for since, names in TABLES_ADDED.items()
        if since > version
        for name in names
    }
    return tuple(name for name in TABLE_TYPES if name not in missing)


def _columns(name: str, version: int) -> tuple[str, ...]:
    """Return the columns of a table in a table format version."""
    missing = {
        column
        for since, tables in COLUMNS_ADDED.items()
        if since > version
        for column in tables.get(name, ())
    }
    return tuple(
        column for column in _fields(TABLE_TYPES[name]) if column not in missing
    )


@cache
def _row_adapter(row_type: RowType) -> TypeAdapter[TableRow]:
    return TypeAdapter(row_type)


def _check_directory(directory: Path, *, create: bool) -> None:
    try:
        info = directory.lstat()
    except FileNotFoundError:
        if not create:
            raise TableIOError("Analysis table directory is missing") from None
        try:
            directory.mkdir(mode=0o700, parents=True)
        except FileExistsError:
            pass
        except OSError:
            raise TableIOError("Analysis table directory is unavailable") from None
        try:
            info = directory.lstat()
        except OSError:
            raise TableIOError("Analysis table directory is unavailable") from None
    except OSError:
        raise TableIOError("Analysis table directory is unavailable") from None
    if not stat.S_ISDIR(info.st_mode):
        raise TableIOError("Analysis table path must be a directory")
    if stat.S_IMODE(info.st_mode) != 0o700:
        raise TableIOError("Analysis table directory must have mode 0700")


def _expected_filenames() -> set[str]:
    return {"manifest.json", "diffs", *(f"{name}.csv" for name in TABLE_TYPES)}


def _check_entries(directory: Path) -> None:
    try:
        entries = tuple(directory.iterdir())
    except OSError:
        raise TableIOError("Analysis table directory cannot be read") from None
    expected = _expected_filenames()
    if {entry.name for entry in entries} - expected:
        raise TableIOError("Analysis table directory contains an unexpected file")
    for entry in entries:
        try:
            info = entry.lstat()
        except OSError:
            raise TableIOError("Analysis table file is unavailable") from None
        if entry.name == "diffs":
            if not stat.S_ISDIR(info.st_mode):
                raise TableIOError("Analysis table diff path must be a directory")
            if stat.S_IMODE(info.st_mode) != 0o700:
                raise TableIOError("Analysis table diff directory must have mode 0700")
            _check_diff_entries(entry)
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise TableIOError("Analysis table files must be private regular files")
        if stat.S_IMODE(info.st_mode) != 0o600:
            raise TableIOError("Analysis table files must have mode 0600")


def _check_diff_entries(directory: Path) -> None:
    try:
        folders = tuple(directory.iterdir())
    except OSError:
        raise TableIOError("Analysis table diff directory cannot be read") from None
    for folder in folders:
        try:
            info = folder.lstat()
        except OSError:
            raise TableIOError("Analysis table diff entry is unavailable") from None
        if not stat.S_ISDIR(info.st_mode):
            raise TableIOError("Analysis table diff entries must be directories")
        if stat.S_IMODE(info.st_mode) != 0o700:
            raise TableIOError("Analysis table diff directories must have mode 0700")
        try:
            files = tuple(folder.iterdir())
        except OSError:
            raise TableIOError("Analysis table diff directory cannot be read") from None
        for path in files:
            try:
                file_info = path.lstat()
            except OSError:
                raise TableIOError("Analysis table diff file is unavailable") from None
            if (
                path.suffix != ".diff"
                or not stat.S_ISREG(file_info.st_mode)
                or file_info.st_nlink != 1
            ):
                raise TableIOError("Analysis table diffs must be private regular files")
            if stat.S_IMODE(file_info.st_mode) != 0o600:
                raise TableIOError("Analysis table diffs must have mode 0600")


def _is_optional(annotation: object) -> bool:
    return type(None) in get_args(annotation)


def _base_type(annotation: object) -> object:
    if _is_optional(annotation):
        return next(item for item in get_args(annotation) if item is not type(None))
    return annotation


@cache
def _type_hints(row_type: RowType) -> dict[str, object]:
    return get_type_hints(row_type)


def _as_cell(value: object, annotation: object) -> str:
    target = _base_type(annotation)
    if value is None:
        if _is_optional(annotation):
            return ""
        raise TableIOError("A required table value is missing")
    if get_origin(target) is Literal:
        if type(value) is not str or value not in get_args(target):
            raise TableIOError("A table choice has an invalid value")
        return value
    if target is str:
        if type(value) is not str:
            raise TableIOError("A table text value has the wrong type")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise TableIOError("A table text value is invalid Unicode") from None
        return value
    if target is bool:
        if type(value) is not bool:
            raise TableIOError("A table boolean value has the wrong type")
        return "true" if value else "false"
    if target is int:
        if type(value) is not int:
            raise TableIOError("A table integer value has the wrong type")
        if abs(value) > MAX_SAFE_INTEGER:
            raise TableIOError("A table integer value exceeds the safe range")
        return str(value)
    if target is float:
        if type(value) is not float or not math.isfinite(value):
            raise TableIOError("A table number value has the wrong type")
        return repr(value)
    if get_origin(target) is tuple:
        if type(value) is not tuple:
            raise TableIOError("A table list value has the wrong type")
        tuple_items = cast(tuple[object, ...], value)
        if any(type(item) is not str for item in tuple_items):
            raise TableIOError("A table list value has the wrong type")
        return json.dumps(tuple_items, ensure_ascii=False, separators=(",", ":"))
    raise TableIOError("A table column has an unsupported type")


def _validate_row(row: object, row_type: RowType) -> TableRow:
    if type(row) is not row_type:
        raise TableIOError("A table row has the wrong type")
    values = {item.name: getattr(row, item.name) for item in fields(row_type)}
    try:
        raw = json.dumps(values, ensure_ascii=False, separators=(",", ":"))
        return _row_adapter(row_type).validate_json(raw, strict=True)
    except (TypeError, ValueError):
        raise TableIOError("A table row has invalid values") from None


def _csv_line(cells: Sequence[str]) -> bytes:
    """Encode one CSV line as the standard writer does."""
    buffer = io.StringIO(newline="")
    csv.writer(buffer, lineterminator="\n").writerow(cells)
    try:
        return buffer.getvalue().encode("utf-8")
    except UnicodeEncodeError:
        raise TableIOError("Analysis table text is invalid Unicode") from None


@dataclass(slots=True)
class _Open:
    """Hold one table that is being written to its temporary file."""

    path: Path
    stream: BinaryIO
    hasher: Any
    columns: tuple[str, ...]
    hints: dict[str, object]
    size: int = 0
    rows: int = 0


class TableWriter:
    """Write each table row by row and publish the set with its manifest.

    Each table goes to a private temporary file while its digest, size, and
    row count are measured. `publish` replaces the retained tables and writes
    the manifest last; `discard` removes the unpublished files. Memory does
    not grow with the number of rows.
    """

    def __init__(
        self, directory: Path, world_digest: str, accounting_digest: str | None
    ) -> None:
        _check_directory(directory, create=True)
        _check_entries(directory)
        self.directory = directory
        self.world_digest = world_digest
        self.accounting_digest = accounting_digest
        self._open: dict[str, _Open] = {}
        try:
            for name, row_type in TABLE_TYPES.items():
                descriptor, temporary = tempfile.mkstemp(
                    prefix=".mase-output-", dir=directory
                )
                table = _Open(
                    Path(temporary),
                    os.fdopen(descriptor, "wb"),
                    hashlib.sha256(),
                    _fields(row_type),
                    _type_hints(row_type),
                )
                self._open[name] = table
                self._write(table, _csv_line(table.columns))
        except BaseException:
            self.discard()
            raise

    def write(self, name: str, row: TableRow) -> None:
        """Validate one row and append it to its table."""
        table = self._open[name]
        validated = _validate_row(row, TABLE_TYPES[name])
        cells = [
            _as_cell(getattr(validated, column), table.hints[column])
            for column in table.columns
        ]
        line = _csv_line(cells)
        if len(line) > MAX_ROW_BYTES:
            raise TableIOError("An analysis table row exceeds its byte limit")
        self._write(table, line)
        table.rows += 1

    def _write(self, table: _Open, line: bytes) -> None:
        try:
            table.stream.write(line)
        except OSError:
            raise TableIOError("Analysis table files could not be written") from None
        table.hasher.update(line)
        table.size += len(line)

    def publish(self) -> TableManifest:
        """Publish every table, then the manifest. Return the manifest."""
        try:
            for table in self._open.values():
                table.stream.flush()
                os.fsync(table.stream.fileno())
                table.stream.close()
            manifest = TableManifest(
                world_digest=self.world_digest,
                accounting_digest=self.accounting_digest,
                table_version=TABLE_VERSION,
                tables={
                    name: TableFile(
                        rows=table.rows,
                        sha256=table.hasher.hexdigest(),
                        bytes=table.size,
                    )
                    for name, table in self._open.items()
                },
            )
            raw = json.dumps(
                manifest.model_dump(mode="json"),
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            if len(raw) > MAX_MANIFEST_BYTES:
                raise TableIOError("Analysis table manifest exceeds its byte limit")
            for name, table in self._open.items():
                replace_file(table.path, self.directory / f"{name}.csv")
            self._open.clear()
            _publish(self.directory / "manifest.json", raw)
        except OSError:
            raise TableIOError("Analysis table files could not be written") from None
        except ValueError as error:
            if isinstance(error, TableIOError):
                raise
            raise TableIOError("Analysis table files could not be written") from None
        finally:
            self.discard()
        return manifest

    def discard(self) -> None:
        """Remove every table file that was not published."""
        for table in self._open.values():
            table.stream.close()
            table.path.unlink(missing_ok=True)
        self._open.clear()


def _publish(path: Path, raw: bytes) -> None:
    try:
        if path.exists() or path.is_symlink():
            replace_private(path, raw)
        else:
            write_private(path, raw)
    except (OSError, ValueError):
        raise TableIOError("Analysis table files could not be written") from None


def write_tables(tables: RunTables, directory: Path) -> TableManifest:
    """Write verified table rows and publish the manifest last."""
    writer = TableWriter(directory, tables.world_digest, tables.accounting_digest)
    try:
        for name in TABLE_TYPES:
            value = getattr(tables, name)
            if type(value) is not tuple:
                raise TableIOError("Analysis table rows must use tuples")
            for row in cast(tuple[TableRow, ...], value):
                writer.write(name, row)
        return writer.publish()
    finally:
        writer.discard()


@dataclass(frozen=True, slots=True)
class TableBudget:
    """Bound the table bytes that one load may read into memory.

    `file_bytes` bounds one table file and `total_bytes` all of them. A
    trusted caller can raise both. `iter_rows` streams a table of any size.
    """

    file_bytes: int
    total_bytes: int


DEFAULT_TABLE_BUDGET = TableBudget(file_bytes=2**30, total_bytes=4 * 2**30)


def _open_file(path: Path) -> BinaryIO:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise TableIOError("Analysis table file could not be read") from None
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise TableIOError("Analysis table files must be private regular files")
        return os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise


def _read_file(path: Path, *, limit: int) -> bytes:
    try:
        with _open_file(path) as stream:
            raw = stream.read(limit + 1)
    except OSError:
        raise TableIOError("Analysis table file could not be read") from None
    if len(raw) > limit:
        raise TableIOError("Analysis table file exceeds its byte limit")
    return raw


def _from_cell(cell: str, annotation: object) -> JsonValue:
    target = _base_type(annotation)
    if cell == "" and _is_optional(annotation):
        return None
    if get_origin(target) is Literal:
        if cell not in get_args(target):
            raise TableIOError("Analysis table choice is invalid")
        return cell
    if target is str:
        return cell
    if target is bool:
        if cell not in {"true", "false"}:
            raise TableIOError("Analysis table boolean cell is invalid")
        return cell == "true"
    if target is int:
        if len(cell) > 17 or _INTEGER.fullmatch(cell) is None:
            raise TableIOError("Analysis table integer cell is invalid")
        value = int(cell)
        if str(value) != cell or abs(value) > MAX_SAFE_INTEGER:
            raise TableIOError("Analysis table integer cell is invalid")
        return value
    if target is float:
        try:
            value = float(cell)
        except ValueError:
            raise TableIOError("Analysis table number cell is invalid") from None
        if not math.isfinite(value):
            raise TableIOError("Analysis table number cell is invalid")
        return value
    if get_origin(target) is tuple:
        try:
            value = parse_json(cell, max_bytes=MAX_ROW_BYTES)
        except ValueError:
            raise TableIOError("Analysis table list cell is invalid") from None
        if not isinstance(value, list) or any(type(item) is not str for item in value):
            raise TableIOError("Analysis table list cell is invalid")
        return value
    raise TableIOError("Analysis table column has an unsupported type")


# The CSV field limit is global. Readers raise it while any table stream is
# open and restore the caller's value when the last stream ends.
_field_limit_users = [0, 0]


def _raise_field_limit() -> None:
    with _CSV_LIMIT_LOCK:
        if _field_limit_users[0] == 0:
            _field_limit_users[1] = csv.field_size_limit(MAX_ROW_BYTES)
        _field_limit_users[0] += 1


def _restore_field_limit() -> None:
    with _CSV_LIMIT_LOCK:
        _field_limit_users[0] -= 1
        if _field_limit_users[0] == 0:
            csv.field_size_limit(_field_limit_users[1])


class _Hashing(io.RawIOBase):
    """Count and hash the bytes that a reader takes from a file."""

    def __init__(self, stream: BinaryIO) -> None:
        self.stream = stream
        self.hasher = hashlib.sha256()
        self.size = 0

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        data = self.stream.read(len(buffer))
        buffer[: len(data)] = data
        self.hasher.update(data)
        self.size += len(data)
        return len(data)


def _rows(
    directory: Path, name: str, entry: TableFile, version: int
) -> Iterator[TableRow]:
    """Yield the validated rows of one table file.

    The file's bytes, digest, and row count must equal its manifest entry;
    the check completes when the last row has been read.
    """
    row_type = TABLE_TYPES[name]
    column_names = _columns(name, version)
    hints = _type_hints(row_type)
    with _open_file(directory / f"{name}.csv") as raw:
        # The size is known before reading; the digest when the stream ends.
        if os.fstat(raw.fileno()).st_size != entry.bytes:
            raise TableIOError("Analysis table digest or size differs from manifest")
        counted = _Hashing(raw)
        text = io.TextIOWrapper(
            io.BufferedReader(counted), encoding="utf-8", errors="strict", newline=""
        )
        rows = 0
        _raise_field_limit()
        try:
            reader = csv.reader(text, strict=True)
            try:
                header = next(reader)
            except StopIteration:
                raise TableIOError("Analysis table has no header") from None
            if header != list(column_names):
                raise TableIOError("Analysis table header is invalid")
            for cells in reader:
                if len(cells) != len(column_names):
                    raise TableIOError("Analysis table row has the wrong column count")
                rows += 1
                if rows > entry.rows:
                    raise TableIOError("Analysis table row count differs from manifest")
                converted = {
                    column: _from_cell(cell, hints[column])
                    for column, cell in zip(column_names, cells, strict=True)
                }
                try:
                    row_json = json.dumps(
                        converted, ensure_ascii=False, separators=(",", ":")
                    )
                    yield _row_adapter(row_type).validate_json(row_json, strict=True)
                except (TypeError, ValueError):
                    raise TableIOError(
                        "Analysis table row has invalid values"
                    ) from None
        except UnicodeDecodeError:
            raise TableIOError("Analysis table is not valid UTF-8") from None
        except csv.Error:
            raise TableIOError("Analysis table CSV is malformed") from None
        finally:
            _restore_field_limit()
    if rows != entry.rows:
        raise TableIOError("Analysis table row count differs from manifest")
    if counted.size != entry.bytes or counted.hasher.hexdigest() != entry.sha256:
        raise TableIOError("Analysis table digest or size differs from manifest")


def read_manifest(directory: Path) -> TableManifest:
    """Read and check the table manifest of a run's table folder."""
    _check_directory(directory, create=False)
    _check_entries(directory)
    raw = _read_file(directory / "manifest.json", limit=MAX_MANIFEST_BYTES)
    try:
        parse_json(raw, max_bytes=MAX_MANIFEST_BYTES)
        manifest = TableManifest.model_validate_json(raw)
    except ValueError:
        raise TableIOError("Analysis table manifest is invalid") from None
    if set(manifest.tables) != set(_table_names(manifest.table_version)):
        raise TableIOError("Analysis table manifest names are invalid")
    return manifest


def check_tables(directory: Path) -> TableManifest:
    """Validate every table file against its manifest without keeping rows."""
    manifest = read_manifest(directory)
    for name in _table_names(manifest.table_version):
        for _ in _rows(directory, name, manifest.tables[name], manifest.table_version):
            pass
    return manifest


def stream_table(directory: Path, name: str) -> Iterator[TableRow]:
    """Yield the rows of one table and check the file when the stream ends.

    A table of an earlier format version that lacks `name` yields no rows.
    """
    if name not in TABLE_TYPES:
        raise TableIOError("Analysis table name is unknown")
    manifest = read_manifest(directory)
    if name not in manifest.tables:
        return
    yield from _rows(directory, name, manifest.tables[name], manifest.table_version)


def read_tables(
    directory: Path, budget: TableBudget = DEFAULT_TABLE_BUDGET
) -> RunTables:
    """Read and validate a complete table set from its closed manifest.

    Raise `TableIOError` before reading when a file or the set exceeds the
    budget. A table set of an earlier format version gives empty rows for the
    tables that the version lacks, and default values for the columns it lacks.
    """
    manifest = read_manifest(directory)
    entries = manifest.tables.values()
    if any(item.bytes > budget.file_bytes for item in entries) or (
        sum(item.bytes for item in entries) > budget.total_bytes
    ):
        raise TableIOError(
            "Analysis tables exceed the read budget. Pass a larger table_budget, "
            "or stream one table with iter_rows"
        )
    version = manifest.table_version
    table_rows: dict[str, tuple[TableRow, ...]] = {name: () for name in TABLE_TYPES}
    for name in _table_names(version):
        table_rows[name] = tuple(_rows(directory, name, manifest.tables[name], version))
    return RunTables(
        world_digest=manifest.world_digest,
        accounting_digest=manifest.accounting_digest,
        participants=cast(tuple[ParticipantRow, ...], table_rows["participants"]),
        activity=cast(tuple[ActivityRow, ...], table_rows["activity"]),
        interventions=cast(tuple[InterventionRow, ...], table_rows["interventions"]),
        rounds=cast(tuple[RoundRow, ...], table_rows["rounds"]),
        actions=cast(tuple[ActionRow, ...], table_rows["actions"]),
        messages=cast(tuple[MessageRow, ...], table_rows["messages"]),
        deliveries=cast(tuple[DeliveryRow, ...], table_rows["deliveries"]),
        documents=cast(tuple[DocumentRow, ...], table_rows["documents"]),
        records=cast(tuple[RecordRow, ...], table_rows["records"]),
        due=cast(tuple[DueRow, ...], table_rows["due"]),
        access=cast(tuple[AccessRow, ...], table_rows["access"]),
        turns=cast(tuple[TurnRow, ...], table_rows["turns"]),
        dispatches=cast(tuple[DispatchRow, ...], table_rows["dispatches"]),
        notices=cast(tuple[NoticeRow, ...], table_rows["notices"]),
        table_version=version,
    )
