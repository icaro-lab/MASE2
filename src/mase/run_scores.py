"""Score a completed run again from its verified evidence.

A score is analysis: a fixed scorer can read the same evidence again. Each
later report is saved under its scorer version in `results/scores/`, next to
the score of the run, which stays unchanged.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from mase.encoding import canonical_bytes
from mase.run_artifacts import read_private, write_private
from mase.run_checksums import write_checksums
from mase.run_layout import RunLayout
from mase.run_provenance import verify_run
from mase.schema_types import decode_wire_model
from mase.scoring import (
    MAX_SCORE_BYTES,
    ScoreReport,
    ScorerIdentity,
    validate_score_report,
)

if TYPE_CHECKING:
    from pathlib import Path

    from mase.application import ScorerCallback


def score_path(directory: Path, identity: ScorerIdentity) -> Path:
    """Return the file of a later score report of one scorer version."""
    return RunLayout(directory).scores / f"{identity.scorer_id}@{identity.version}.json"


def read_score(directory: Path, identity: ScorerIdentity) -> ScoreReport | None:
    """Return the report of one scorer version for a run, or None.

    The score of the run counts when its scorer identity matches; otherwise
    a later report in `results/scores/` does.
    """
    layout = RunLayout(directory)
    for path in (layout.score, score_path(directory, identity)):
        if not path.is_file():
            continue
        report = decode_wire_model(
            ScoreReport,
            read_private(path, limit=MAX_SCORE_BYTES),
            max_bytes=MAX_SCORE_BYTES,
        )
        if (report.scorer_id, report.scorer_version) == (
            identity.scorer_id,
            identity.version,
        ):
            return report
    return None


def score_run(
    directory: Path, scorer: ScorerCallback, identity: ScorerIdentity
) -> ScoreReport:
    """Score a completed run with verified world evidence, and save the report.

    The run is verified first, so the installed build must be the build that
    made it. A report that exists for this scorer version is returned
    unchanged; a scorer version that now gives another report is refused.
    Give a changed scorer a new version. The checksum manifest is rewritten
    to include the new file.
    """
    verified = verify_run(directory)
    if (
        verified.status.execution != "completed"
        or verified.status.world_evidence != "verified"
        or verified.tables is None
    ):
        raise ValueError(
            "Only a completed run with verified world evidence and tables can be scored"
        )
    accounting = None if verified.accounting is None else verified.accounting.digest
    report = validate_score_report(
        verified.world,
        identity,
        scorer(verified.world, verified.accounting, verified.tables),
        accounting_digest=accounting,
    )
    data = canonical_bytes(report.model_dump(mode="json"))
    existing = read_score(directory, identity)
    if existing is not None:
        if canonical_bytes(existing.model_dump(mode="json")) != data:
            raise ValueError(
                "This scorer version already gave another report for the run; "
                "give a changed scorer a new version"
            )
        return existing
    path = score_path(directory, identity)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_private(path, data)
    write_checksums(directory)
    return report
