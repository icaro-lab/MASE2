"""Copy a verified run with its project source into a self-contained folder."""

import os
import shutil
import stat
import tempfile
from pathlib import Path
from typing import BinaryIO, cast

from mase.run_artifacts import read_private, write_private
from mase.run_checksums import inventory, verify_checksums, write_checksums
from mase.run_layout import require_external_output
from mase.run_provenance import verify_run


def _target(root: Path, name: str) -> Path:
    """Create each directory with owner-only access, including parents."""
    path = root / name
    folder = root
    for part in Path(name).parts[:-1]:
        folder = folder / part
        folder.mkdir(mode=0o700, exist_ok=True)
        if folder.lstat().st_mode != stat.S_IFDIR | 0o700:
            raise ValueError("Export requires private directories.")
    return path


def export_run(directory: Path, destination: Path) -> None:
    """Copy verified artifacts and bundle sources in a new directory.

    Working state is excluded. If publication fails, preserve the partial copy
    for inspection. Retrying requires a new destination.
    """
    require_external_output(directory, destination)
    verified = verify_run(directory, table_budget=None)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Export destination already exists")
    with tempfile.TemporaryDirectory(
        prefix=".mase-export-", dir=destination.parent
    ) as temporary:
        staging = Path(temporary) / "run"
        staging.mkdir(mode=0o700)
        for name, source in inventory(directory).items():
            target = _target(staging, name)
            write_private(
                target, lambda stream, source=source: _copy_file(source, stream)
            )
        if not (staging / "sources").exists():
            source_root = verified.manifest.source_directory(directory)
            for name, source in inventory(source_root).items():
                target = _target(staging, f"sources/{name}")
                write_private(target, read_private(source, limit=64 * 1024 * 1024))
        write_checksums(staging)
        verify_run(staging, table_budget=None)
        # mkdir claims the name without replacing a directory created by another caller.
        destination.mkdir(mode=0o700)
        # Both folders are on the destination filesystem. Link each verified
        # file without overwriting an existing path, then remove the staging link.
        files = inventory(staging)
        files["checksums.sha256"] = staging / "checksums.sha256"
        for name, source in files.items():
            target = _target(destination, name)
            os.link(source, target)
            source.unlink()
        verify_checksums(destination)


def _copy_file(source: Path, stream: object) -> None:
    # The inventory and final verification check copied bytes and all bindings.
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), "rb") as opened:
        shutil.copyfileobj(opened, cast(BinaryIO, stream), length=1024 * 1024)
