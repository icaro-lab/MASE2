"""Seal retained run files and check their exact inventory."""

import os
import re
import stat
from pathlib import Path

from mase.input_errors import RunCheckFailed
from mase.run_artifacts import private_digest, read_private, replace_private

MAX_FILES = 100_000
MAX_MANIFEST_BYTES = 32 * 1024 * 1024


def inventory(root: Path) -> dict[str, Path]:
    """List regular private artifacts without following links or working state."""
    if root.is_symlink() or not root.is_dir():
        raise RunCheckFailed("Run must be a regular directory")
    result: dict[str, Path] = {}
    for base, directories, files in os.walk(root, followlinks=False):
        directory = Path(base)
        for name in list(directories):
            child = directory / name
            if child.is_symlink():
                raise RunCheckFailed("Run directories cannot contain links")
            if directory == root and name == ".state":
                directories.remove(name)
        if len(directory.relative_to(root).parts) > 64:
            raise RunCheckFailed("Run directories exceed the depth limit")
        for name in files:
            path = directory / name
            relative = path.relative_to(root).as_posix()
            if relative == "checksums.sha256":
                continue
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise RunCheckFailed(
                    "Run artifacts must be regular files without links"
                )
            if "\n" in relative or "\r" in relative or "\\" in relative:
                raise RunCheckFailed("Artifact name cannot be represented in checksums")
            result[relative] = path
            if len(result) > MAX_FILES:
                raise RunCheckFailed("Run contains too many artifact files")
    return result


def write_checksums(root: Path) -> None:
    files = inventory(root)
    content = "".join(
        f"{private_digest(path)}  {name}\n" for name, path in sorted(files.items())
    ).encode()
    if len(content) > MAX_MANIFEST_BYTES:
        raise RunCheckFailed("Checksum manifest exceeds its byte limit")
    replace_private(root / "checksums.sha256", content)
    verify_checksums(root)


def _expected(root: Path) -> dict[str, str]:
    raw = read_private(root / "checksums.sha256", limit=MAX_MANIFEST_BYTES).decode(
        "utf-8"
    )
    expected: dict[str, str] = {}
    for line in raw.splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
        if match is None or match[2] in expected:
            raise RunCheckFailed("Checksum manifest has an invalid or repeated entry")
        expected[match[2]] = match[1]
    return expected


def check_run_summary(root: Path) -> None:
    """Check the inputs and cost used to continue a study without replaying it."""
    expected = _expected(root)
    files = _inventory(root, expected)
    for name, path in files.items():
        if name in {"run.json", "status.json"} or (
            name.startswith("results/") and name.endswith(".json")
        ):
            if private_digest(path) != expected[name]:
                raise RunCheckFailed("Run metadata or score differs from its checksum")


def _inventory(root: Path, expected: dict[str, str]) -> dict[str, Path]:
    files = inventory(root)
    if set(files) != set(expected):
        raise RunCheckFailed("Retained file inventory differs from its checksums")
    return files


def verify_checksums(root: Path) -> None:
    """Require one matching SHA-256 entry for every retained run file."""
    expected = _expected(root)
    files = _inventory(root, expected)
    for name, path in files.items():
        if private_digest(path) != expected[name]:
            raise RunCheckFailed("Retained file differs from its checksum")
