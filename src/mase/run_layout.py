"""Locate the files of a saved run."""

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

# A run folder as callers name it: a text path or a path object.
type RunPath = str | os.PathLike[str]


class HasDirectory(Protocol):
    """A run result, or another value that names its run folder."""

    @property
    def directory(self) -> Path: ...


def run_directory(run: RunPath | HasDirectory) -> Path:
    """Return the folder of a run named by a path or by a run result."""
    if isinstance(run, str | os.PathLike):
        return Path(run)
    return run.directory


def require_external_output(directory: Path, output: Path) -> None:
    """Keep new files outside the run covered by its checksums."""
    if output.resolve().is_relative_to(directory.resolve()):
        raise ValueError(
            "Choose an output path outside the run folder to preserve its checksums."
        )


def local_name(value: object) -> str:
    """Require a bounded directory component supplied by the caller."""
    if (
        not isinstance(value, str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value) is None
    ):
        raise ValueError(
            "Use a local name with letters, numbers, dots, underscores, or hyphens"
        )
    return value


@dataclass(frozen=True, slots=True)
class RunLayout:
    root: Path

    @property
    def state(self) -> Path:
        return self.root / ".state"

    @property
    def database(self) -> Path:
        return self.state / "execution.sqlite"

    @property
    def checkpoints(self) -> Path:
        return self.state / "checkpoints"

    @property
    def inputs(self) -> Path:
        return self.root / "run.json"

    @property
    def status(self) -> Path:
        return self.root / "status.json"

    @property
    def world(self) -> Path:
        return self.root / "evidence" / "world.jsonl"

    @property
    def accounting(self) -> Path:
        return self.root / "evidence" / "accounting.jsonl"

    @property
    def score(self) -> Path:
        return self.root / "results" / "score.json"

    @property
    def scores(self) -> Path:
        """Hold the score reports made after the run, one per scorer version."""
        return self.root / "results" / "scores"

    @property
    def tables(self) -> Path:
        return self.root / "tables"

    @property
    def transcripts(self) -> Path:
        return self.root / "transcripts"

    @property
    def checksums(self) -> Path:
        return self.root / "checksums.sha256"
