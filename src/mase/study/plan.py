"""Define the study settings and planned replicate counts."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Literal

from pydantic import BeforeValidator, Field, model_validator

from mase.encoding import canonical_bytes
from mase.run_layout import local_name
from mase.schema_types import (
    MAX_SAFE_INTEGER,
    Counter,
    PositiveCounter,
    WireModel,
    integer_version,
)

STUDY_FORMAT = 2
DEFAULT_MAX_ATTEMPTS = 1
MAX_SUMMARY_BYTES = 32 * 1024 * 1024
MAX_STUDY_BYTES = 64 * 1024


type Plan = tuple[tuple[str, PositiveCounter], ...]


def plan_for(conditions: Sequence[str] | None, replicates: int | None) -> Plan:
    if conditions is None and replicates is None:
        return ()
    if (
        isinstance(conditions, str)
        or not conditions
        or type(replicates) is not int
        or not 1 <= replicates <= MAX_SAFE_INTEGER
    ):
        raise ValueError(
            "Supply condition names and a positive integer for replicates."
        )
    names = tuple(local_name(c) for c in conditions)
    if len(set(map(str.casefold, names))) != len(names):
        raise ValueError("Condition names must differ even when case is ignored.")
    return tuple((name, replicates) for name in names)


class StudyInfo(WireModel):
    """Identify a study and fix its replacement rule.

    Format 1 studies index one run for each replicate in a mutable
    `runs.csv`. MASE opens them for reading only.
    """

    schema_version: Annotated[Literal[1, 2], BeforeValidator(integer_version)] = (
        STUDY_FORMAT
    )
    id: str
    description: str = Field(max_length=8192)
    created_at: str
    mase_version: str = Field(min_length=1, max_length=128)
    max_cost_nanodollars: Counter | None = None
    # Attempts allowed for each cell, including the first.
    max_attempts: int = Field(default=DEFAULT_MAX_ATTEMPTS, ge=1, le=100)
    plan: Plan = ()
    vary: tuple[str, ...] = ()

    def extend(self, requested: Plan) -> StudyInfo:
        targets = dict(self.plan)
        for name, count in requested:
            targets[name] = max(count, targets.get(name, 0))
        if tuple(targets.items()) == self.plan:
            return self
        return StudyInfo.model_validate(
            {**self.model_dump(), "plan": tuple(targets.items())}
        )

    @model_validator(mode="after")
    def check_plan(self) -> StudyInfo:
        names = {local_name(c).casefold() for c, _ in self.plan}
        if len(names) != len(self.plan):
            raise ValueError("Condition names must differ even when case is ignored.")
        if len(set(self.vary)) != len(self.vary):
            raise ValueError("List each variable field once.")
        for path in self.vary:
            if path == "seed":
                continue
            if path.startswith("project.manifest."):
                local_name(path.removeprefix("project.manifest."))
            elif path.startswith("records.") and path.endswith(".value"):
                local_name(path.removeprefix("records.").removesuffix(".value"))
            else:
                raise ValueError(f"Unknown replicate field {path}.")
        return self


def metadata_bytes(info: StudyInfo) -> bytes:
    data = canonical_bytes(info.model_dump(mode="json"))
    if len(data) > MAX_STUDY_BYTES:
        raise ValueError("Study settings exceed the file size limit.")
    return data


def in_plan(replicate: str, count: int) -> bool:
    """Match the exact generated name without expanding a large plan."""
    if not replicate.startswith("r") or not replicate[1:].isdigit():
        return False
    number = int(replicate[1:])
    return 1 <= number <= count and replicate == f"r{number:02d}"
