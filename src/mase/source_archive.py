"""Measure source identity and retain project files in a verified directory.

A project root keeps its Python and SQL files and the data paths that the
project declares. The walk skips hidden folders, build and output folders,
folders that hold a run or a study, and the folders the project excludes.
"""

import errno
import hashlib
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal

from pydantic import BeforeValidator, Field

from mase.authoring_errors import AuthoringError, AuthoringReason
from mase.encoding import canonical_bytes, digest
from mase.run_artifacts import read_private, write_private
from mase.schema_types import (
    ContentDigest,
    WireModel,
    decode_wire_model,
    integer_version,
)

MAX_SOURCE_FILES = 2048
MAX_SOURCE_FILE_BYTES = 2_097_152
MAX_SOURCE_TOTAL_BYTES = 16_777_216
MAX_SOURCE_INDEX_BYTES = 32_000_000
MAX_SOURCE_DIRECTORY_ENTRIES = 8192
MAX_SOURCE_DIRECTORY_DEPTH = 64
MAX_ROOT_NAME_LENGTH = 32
CODE_SUFFIXES = frozenset({".py", ".sql"})
SKIPPED_FOLDERS = frozenset({"__pycache__", "runs", "studies", "dist", "build"})
# A folder that holds one of these files is run or study output, never source.
OUTPUT_MARKERS = ("run.json", "study.json")


@dataclass(frozen=True, slots=True)
class SourceRoot:
    """Name a source folder, the data paths it declares, and the folders it skips.

    `data` and `exclude` hold paths relative to `path`.
    """

    role: Literal["project", "platform"]
    name: str
    path: Path
    data: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()


class SourceRootIdentity(WireModel):
    name: Annotated[str, Field(min_length=1, max_length=32)]
    role: Literal["project", "platform"]
    digest: ContentDigest
    file_count: Annotated[int, Field(ge=1, le=MAX_SOURCE_FILES)]
    total_bytes: Annotated[int, Field(ge=0, le=MAX_SOURCE_TOTAL_BYTES)]


class SourceFile(WireModel):
    path: Annotated[str, Field(min_length=1, max_length=512)]
    digest: ContentDigest
    size_bytes: Annotated[int, Field(ge=0, le=MAX_SOURCE_FILE_BYTES)]


class SourceIndex(WireModel):
    schema_version: Annotated[Literal[1], BeforeValidator(integer_version)] = 1
    root: SourceRootIdentity
    files: tuple[SourceFile, ...] = Field(min_length=1, max_length=MAX_SOURCE_FILES)


def _root_name(value: str) -> str:
    if re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", value) is None:
        raise ValueError("Source root name must use the lowercase name grammar")
    return value


def _member_path(value: str) -> PurePosixPath:
    if "\\" in value or any(ord(character) < 32 for character in value):
        raise ValueError("Source store path contains an unsupported character")
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or not path.parts
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise ValueError("Source store path is not a safe relative path")
    if value.startswith("/") or "//" in value or path.as_posix() != value:
        raise ValueError("Source store path is not normalized")
    if any(part == ".env" or part.startswith(".env.") for part in path.parts):
        raise ValueError("Source store cannot contain environment files")
    return path


def _excluded_environment_name(name: str) -> bool:
    return name == ".env" or name.startswith(".env.")


def _relative(value: str) -> PurePosixPath:
    """Check a declared data or exclude path and return it."""
    path = PurePosixPath(value)
    if (
        not value
        or "\\" in value
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in path.parts)
        or any(_excluded_environment_name(part) for part in path.parts)
    ):
        raise AuthoringError(AuthoringReason.DATA_PATH, value[:128])
    return path


def _output_folder(path: Path) -> bool:
    return any((path / marker).is_file() for marker in OUTPUT_MARKERS)


def _read_member(path: Path, root: Path) -> bytes:
    resolved = path.resolve(strict=True)
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError("Source file is outside its declared root") from exc
    descriptor = os.open(
        path,
        os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
    )
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("Source store members must be regular files")
        if metadata.st_size > MAX_SOURCE_FILE_BYTES:
            raise ValueError("Source file exceeds its size limit")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            content = stream.read(MAX_SOURCE_FILE_BYTES + 1)
        if len(content) > MAX_SOURCE_FILE_BYTES:
            raise ValueError("Source file exceeds its size limit")
        if len(content) != metadata.st_size:
            raise ValueError("Source file changed while it was read")
        return content
    finally:
        os.close(descriptor)


def _root_members(
    root: SourceRoot,
    *,
    max_bytes: int,
    max_files: int,
) -> tuple[SourceRootIdentity, list[tuple[str, bytes]]]:
    _root_name(root.name)
    if root.path.is_symlink():
        raise ValueError("Source roots cannot be symlinks")
    resolved = root.path.resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError("Source roots must be directories")
    members: dict[str, bytes] = {}
    root_hashes: dict[str, str] = {}
    root_bytes = 0
    visited_entries = 0
    # Entries per folder, so an entry-limit error can name the largest folder.
    folder_entries: dict[str, int] = {}
    excluded = {_relative(item) for item in root.exclude}
    declared = [_relative(item) for item in root.data]

    def add(path: Path, member_relative: PurePosixPath) -> None:
        nonlocal root_bytes
        key = member_relative.as_posix()
        if key in root_hashes:
            return
        member_name = f"{root.name}/{key}"
        _member_path(member_name)
        if len(members) >= max_files:
            raise ValueError("Source store has too many files")
        declared_size = path.lstat().st_size
        if root_bytes + declared_size > max_bytes:
            raise ValueError("Source store exceeds its total size limit")
        content = _read_member(path, resolved)
        if root_bytes + len(content) > max_bytes:
            raise ValueError("Source store exceeds its total size limit")
        members[member_name] = content
        root_hashes[key] = hashlib.sha256(content).hexdigest()
        root_bytes += len(content)
        if root_bytes > MAX_SOURCE_TOTAL_BYTES:
            raise ValueError("Source root exceeds its size limit")

    def scan(directory: Path, relative: PurePosixPath) -> list[os.DirEntry[str]]:
        nonlocal visited_entries
        if len(relative.parts) >= MAX_SOURCE_DIRECTORY_DEPTH:
            raise ValueError("Source tree exceeds its directory depth limit")
        folder = relative.as_posix()
        with os.scandir(directory) as found:
            entries: list[os.DirEntry[str]] = []
            for entry in found:
                visited_entries += 1
                folder_entries[folder] = folder_entries.get(folder, 0) + 1
                if visited_entries > MAX_SOURCE_DIRECTORY_ENTRIES:
                    largest = max(folder_entries, key=folder_entries.__getitem__)
                    raise AuthoringError(AuthoringReason.SOURCE_ENTRIES, largest)
                entries.append(entry)
        return sorted(entries, key=lambda entry: entry.name)

    def visit(directory: Path, relative: PurePosixPath, *, data: bool) -> None:
        for entry in scan(directory, relative):
            if _excluded_environment_name(entry.name):
                continue
            member_relative = relative / entry.name
            if entry.is_symlink():
                if data or Path(entry.name).suffix in CODE_SUFFIXES:
                    raise ValueError("Source store cannot contain symlinks")
                continue
            path = Path(entry.path)
            if entry.is_dir(follow_symlinks=False):
                if (
                    entry.name.startswith(".")
                    or (not data and entry.name in SKIPPED_FOLDERS)
                    or member_relative in excluded
                    or _output_folder(path)
                ):
                    continue
                visit(path, member_relative, data=data)
            elif entry.is_file(follow_symlinks=False) and (
                data or path.suffix in CODE_SUFFIXES
            ):
                add(path, member_relative)

    visit(resolved, PurePosixPath(), data=False)
    for relative in declared:
        path = resolved.joinpath(*relative.parts)
        if path.is_symlink() or not path.exists():
            raise AuthoringError(AuthoringReason.DATA_PATH, relative.as_posix())
        if path.is_dir():
            visit(path, relative, data=True)
        elif path.is_file():
            add(path, relative)
    if not members:
        raise ValueError("Source root must contain at least one source file")
    identity = SourceRootIdentity(
        name=root.name,
        role=root.role,
        digest=digest(root_hashes),
        file_count=len(members),
        total_bytes=root_bytes,
    )
    return identity, sorted(members.items())


def measure_source_root(root: SourceRoot) -> SourceRootIdentity:
    """Measure a declared source root with the source store's exact file rules."""
    identity, _ = _root_members(
        root,
        max_bytes=MAX_SOURCE_TOTAL_BYTES,
        max_files=MAX_SOURCE_FILES,
    )
    return identity


def read_source_root(
    root: SourceRoot,
) -> tuple[SourceRootIdentity, tuple[tuple[str, bytes], ...]]:
    """Measure a source root and return each kept file by its relative path."""
    identity, members = _root_members(
        root,
        max_bytes=MAX_SOURCE_TOTAL_BYTES,
        max_files=MAX_SOURCE_FILES,
    )
    prefix = f"{root.name}/"
    return identity, tuple((name.removeprefix(prefix), data) for name, data in members)


def retain_sources(root: SourceRoot, destination: Path) -> SourceRootIdentity:
    """Retain one project root once, or verify the existing identical store."""
    if root.role != "project":
        raise ValueError("Only project sources are copied into a run")
    identity, members = _root_members(
        root, max_bytes=MAX_SOURCE_TOTAL_BYTES, max_files=MAX_SOURCE_FILES
    )
    if destination.exists():
        if verify_sources(destination) != identity:
            raise ValueError("Existing source store has another identity")
        return identity
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=".source-", dir=destination.parent
    ) as temporary:
        staging = Path(temporary)
        files: list[SourceFile] = []
        for name, content in members:
            path = staging.joinpath(*_member_path(name).parts)
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            write_private(path, content)
            files.append(
                SourceFile(
                    path=name,
                    digest=hashlib.sha256(content).hexdigest(),
                    size_bytes=len(content),
                )
            )
        index = SourceIndex(root=identity, files=tuple(files))
        write_private(
            staging / "index.json", canonical_bytes(index.model_dump(mode="json"))
        )
        verify_sources(staging)
        try:
            os.rename(staging, destination)
        except OSError as exc:
            if exc.errno not in {errno.EEXIST, errno.ENOTEMPTY}:
                raise
            if verify_sources(destination) != identity:
                raise ValueError("Source store has another identity") from exc
        descriptor = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    return identity


def verify_sources(directory: Path) -> SourceRootIdentity:
    """Check every indexed source file, its path, and the declared root digest."""
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("Source store must be a regular directory")
    index = decode_wire_model(
        SourceIndex,
        read_private(directory / "index.json", limit=MAX_SOURCE_INDEX_BYTES),
        max_bytes=MAX_SOURCE_INDEX_BYTES,
    )
    paths: set[str] = set()
    hashes: dict[str, str] = {}
    total = 0
    for member in index.files:
        relative = _member_path(member.path)
        if member.path in paths or relative.parts[0] != index.root.name:
            raise ValueError("Source index repeats a path or names another root")
        paths.add(member.path)
        path = directory.joinpath(*relative.parts)
        for parent in path.parents:
            if parent == directory:
                break
            if parent.is_symlink():
                raise ValueError("Source directory links are unavailable")
        content = _read_member(path, directory.resolve())
        identity = hashlib.sha256(content).hexdigest()
        if len(content) != member.size_bytes or identity != member.digest:
            raise ValueError("Source bytes differ from their index")
        hashes[PurePosixPath(*relative.parts[1:]).as_posix()] = identity
        total += len(content)
    actual: set[str] = set()
    entries = 0
    for base, directories, files in os.walk(directory, followlinks=False):
        entries += len(directories) + len(files)
        if (
            entries > MAX_SOURCE_DIRECTORY_ENTRIES
            or len(Path(base).relative_to(directory).parts) > MAX_SOURCE_DIRECTORY_DEPTH
        ):
            raise ValueError("Source store exceeds directory limits")
        for name in directories:
            if (Path(base) / name).is_symlink():
                raise ValueError("Source directory links are unavailable")
        for name in files:
            actual.add((Path(base) / name).relative_to(directory).as_posix())
    if (
        actual != paths | {"index.json"}
        or total != index.root.total_bytes
        or len(paths) != index.root.file_count
        or digest(hashes) != index.root.digest
    ):
        raise ValueError("Source inventory differs from its root identity")
    return index.root
