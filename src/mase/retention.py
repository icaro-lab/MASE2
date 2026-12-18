"""Remove working state only after retained evidence passes verification."""

import os
import stat
from pathlib import Path

from mase.checkpoints import RunnerLease
from mase.run_layout import RunLayout
from mase.run_provenance import verify_run
from mase.state_serialization import read_metadata
from mase.storage import Store

_FILES = frozenset(
    {
        "execution.sqlite",
        "execution.sqlite-wal",
        "execution.sqlite-shm",
        "execution.sqlite-journal",
        "runner.lock",
    }
)


def delete_run_state(directory: Path, *, accounting_path: Path | None = None) -> None:
    """Verify the run, then delete its recognized working files."""
    verified = verify_run(directory, accounting_path=accounting_path, table_budget=None)
    if verified.accounting is not None and verified.accounting.unresolved:
        raise ValueError("Unresolved provider accounting requires working state")
    delete_verified_state(
        directory,
        verified.world.world_digest,
        None if verified.accounting is None else verified.accounting.digest,
    )


def delete_verified_state(
    directory: Path, world_digest: str, accounting_digest: str | None
) -> None:
    """Lock the run folder before removing the recognised working files.

    The caller verified the retained logs. The working history must end with
    the same world and accounting events.
    """
    layout = RunLayout(directory)
    if not layout.state.exists():
        return
    if layout.state.is_symlink() or not layout.state.is_dir():
        raise ValueError("Working state must be a regular directory")
    with RunnerLease(layout.state):
        with Store(layout.database) as store:
            with store.transaction() as connection:
                if read_metadata(connection, "status") != "frozen":
                    raise ValueError("Working state must be frozen before deletion")
                world = connection.execute(
                    "SELECT event_hash FROM events ORDER BY sequence DESC LIMIT 1"
                ).fetchone()
                account = connection.execute(
                    "SELECT event_hash FROM accounting_events ORDER BY sequence DESC LIMIT 1"
                ).fetchone()
                if world is None or world[0] != world_digest:
                    raise ValueError("Retained world differs from working history")
                if account is not None and account[0] != accounting_digest:
                    raise ValueError(
                        "Retain the latest accounting revision before deletion"
                    )
        files: list[Path] = []
        directories: list[Path] = []
        for base, folders, names in os.walk(layout.state, followlinks=False):
            root = Path(base)
            relative = root.relative_to(layout.state)
            if relative.parts and relative.parts[0] not in {"checkpoints", "exports"}:
                raise ValueError("Working state contains an unknown directory")
            for name in folders:
                path = root / name
                if path.is_symlink():
                    raise ValueError("Working state contains a directory link")
                directories.append(path)
            for name in names:
                path = root / name
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("Working state contains a linked or special file")
                if root == layout.state and name not in _FILES:
                    raise ValueError("Working state contains an unknown file")
                if (
                    relative.parts
                    and relative.parts[0] == "exports"
                    and name not in {"world.jsonl", "accounting.jsonl"}
                ):
                    raise ValueError("Working exports contain an unknown file")
                if (
                    relative.parts
                    and relative.parts[0] == "checkpoints"
                    and path.suffix != ".json"
                ):
                    raise ValueError("Checkpoint directory contains an unknown file")
                files.append(path)
        for path in files:
            if path.name != "runner.lock":
                path.unlink()
        for path in sorted(directories, key=lambda item: len(item.parts), reverse=True):
            path.rmdir()
        (layout.state / "runner.lock").unlink()
        layout.state.rmdir()
