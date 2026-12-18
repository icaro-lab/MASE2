"""Bind a run to resolved inputs, sources, and runtime settings."""

import hashlib
import importlib.metadata
import platform
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Annotated, Literal, cast

from pydantic import BeforeValidator, Field, model_validator

from mase.declaration import Schedule, split
from mase.encoding import JsonValue, canonical_bytes
from mase.project_revision import ProjectRevision
from mase.run_settings import (
    DEFAULT_KEEP_STATE,
    DEFAULT_RESUMABLE,
    DEFAULT_TRANSCRIPTS,
    RunSettings,
)
from mase.schema_types import (
    ContentDigest,
    ExecutionId,
    ResourceId,
    WireModel,
    integer_version,
)
from mase.schemas import ExecutionSpec
from mase.source_archive import SourceRoot, SourceRootIdentity, measure_source_root

MAX_RUN_MANIFEST_BYTES = 4_194_304


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class RunIdentity(WireModel):
    execution_id: ExecutionId
    created_at: str
    study: str | None = None
    condition: str | None = None
    replicate: str | None = None
    seed: int
    # The attempt of the study cell that this run makes, from 1.
    attempt: int | None = Field(
        default=None, ge=1, exclude_if=lambda value: value is None
    )


type ProjectPath = Annotated[str, Field(min_length=1, max_length=512)]


class ProjectIdentity(WireModel):
    """Name the project, its declared data paths, and its excluded folders.

    `git` names the commit of the project folder when the folder is in a Git
    repository with at least one commit.
    """

    id: ResourceId
    version: Annotated[str, Field(min_length=1, max_length=128)]
    manifest: dict[str, JsonValue] = Field(default_factory=dict)
    data: tuple[ProjectPath, ...] = Field(default=(), max_length=256)
    exclude: tuple[ProjectPath, ...] = Field(default=(), max_length=256)
    git: ProjectRevision | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class PlatformIdentity(WireModel):
    distribution: Literal["mase"] = "mase"
    version: str
    python: str
    implementation: str
    package_digest: ContentDigest
    dependencies: dict[str, str]


class SourceReference(WireModel):
    scope: Literal["run", "study"] = "run"
    root: SourceRootIdentity

    def directory(self, run: Path, *, attempt: bool = False) -> Path:
        """Return the source folder of a run folder.

        A study run is `runs/<condition>/<replicate>` in a format 1 study and
        `runs/<condition>/<replicate>/<attempt>` in a format 2 study.
        """
        if self.scope == "run" or (run / "sources" / "index.json").is_file():
            return run / "sources"
        # A relative path such as `control/r01/a1` has too few parents.
        run = run.absolute()
        study = run.parents[3] if attempt else run.parents[2]
        return study / "sources" / self.root.digest


class RunManifest(WireModel):
    """Bind a run to its inputs: identity, project, spec, settings, and sources."""

    schema_version: Annotated[Literal[2], BeforeValidator(integer_version)] = 2
    run: RunIdentity
    project: ProjectIdentity
    # A split declaration keeps its interventions in the world log; `spec`
    # then holds the rest and `schedule` names the changes by digest.
    spec: ExecutionSpec
    schedule: Schedule | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    resolved: dict[str, JsonValue]
    agents: tuple[dict[str, JsonValue], ...] = ()
    platform: PlatformIdentity
    sources: SourceReference
    settings: RunSettings
    keep_state: bool = DEFAULT_KEEP_STATE
    # Whether the run folder holds participant transcripts.
    transcripts: bool = DEFAULT_TRANSCRIPTS
    resumable: bool = DEFAULT_RESUMABLE
    scorer: dict[str, JsonValue] | None = None
    actions: dict[str, JsonValue] = Field(default_factory=dict)
    lockfiles: dict[str, ContentDigest] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_identity(self) -> "RunManifest":
        if (
            self.run.execution_id != self.spec.execution_id
            or self.run.seed != self.spec.effective_seed
        ):
            raise ValueError("Run identity differs from the execution specification")
        if self.schedule is not None and self.spec.interventions:
            raise ValueError("A split declaration keeps its changes in the world log")
        if len(canonical_bytes(self.model_dump(mode="json"))) > MAX_RUN_MANIFEST_BYTES:
            raise ValueError("Run inputs exceed their byte limit")
        return self

    def source_directory(self, run: Path) -> Path:
        """Return the folder that holds this run's project sources."""
        return self.sources.directory(run, attempt=self.run.attempt is not None)

    def declares(self, spec: ExecutionSpec) -> bool:
        """Return whether the manifest records exactly `spec`."""
        return declared_inputs(spec) == (self.spec, self.schedule)


def design_digest(manifest: RunManifest, *, include_pacing: bool = False) -> str:
    """Identify the experiment inputs, project code and software versions.

    Assignments without a condition digest also include request pacing.
    """
    return _design(manifest, include_pacing=include_pacing)


def design_fields(
    value: dict[str, JsonValue], *, include_pacing: bool = False
) -> dict[str, JsonValue]:
    """Remove run identity and operational settings from a fresh manifest."""
    for key in ("run", "keep_state", "transcripts"):
        value.pop(key, None)
    project = value.get("project")
    if isinstance(project, dict):
        project.pop("git", None)
    resolved = value.get("resolved")
    if isinstance(resolved, dict):
        resolved.pop("evidence_capacity_bytes", None)
        if not include_pacing:
            resolved.pop("request_pools", None)
    settings = value.get("settings")
    if isinstance(settings, dict) and not include_pacing:
        settings["max_concurrent_requests"] = None
        settings.pop("rate_limit", None)
    spec = cast("dict[str, JsonValue]", value["spec"])
    participants = spec.get("participants")
    if isinstance(participants, list):
        spec["participants"] = [unbound_participant(item) for item in participants]
    return value


def _design(
    manifest: RunManifest,
    *,
    include_pacing: bool = False,
    replicate: str | None = None,
    vary: tuple[str, ...] = (),
) -> str:
    value = manifest.model_dump(mode="json")
    design_fields(value, include_pacing=include_pacing)
    spec = cast("dict[str, JsonValue]", value["spec"])
    value["platform"] = runtime_platform(manifest.platform)
    if replicate is not None:
        # Labels can be copied into the project manifest by the factory.
        metadata = value["project"]["manifest"]
        if (
            metadata.get("replicate") == replicate
            and "project.manifest.replicate" not in vary
        ):
            metadata.pop("replicate")
        for path in vary:
            if path == "seed":
                spec.pop("seed", None)
            elif path.startswith("project.manifest."):
                key = path.removeprefix("project.manifest.")
                if key not in metadata:
                    raise ValueError(f"No project field named {key}")
                metadata.pop(key)
            else:
                record_id = path.removeprefix("records.").removesuffix(".value")
                records = cast("list[dict[str, JsonValue]]", spec.get("records", []))
                record = next((r for r in records if r["record_id"] == record_id), None)
                if record is None:
                    raise ValueError(f"No record named {record_id}")
                record.pop("value", None)
    text = canonical_bytes(value).replace(
        str(manifest.run.execution_id).encode(), b"execution"
    )
    return hashlib.sha256(text).hexdigest()


def condition_digest(
    manifest: RunManifest, replicate: str, vary: tuple[str, ...]
) -> str:
    """Compare replicates while preserving every declared input in the run."""
    return _design(manifest, replicate=replicate, vary=vary)


def runtime_digest(manifest: RunManifest) -> str:
    """Return the digest of the runtime that executes a run.

    The runtime is the platform (the MASE build, the Python minor version,
    and the dependency versions) and the run settings. All runs of one study
    must have the same runtime.
    """
    value = {
        "platform": runtime_platform(manifest.platform),
        "settings": manifest.settings.model_dump(mode="json"),
    }
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def runtime_platform(platform: PlatformIdentity) -> dict[str, JsonValue]:
    """Return the platform identity with the Python minor version only.

    Python patch releases keep the language and the standard library, so
    runs on 3.13.1 and 3.13.2 share a runtime.
    """
    value = platform.model_dump(mode="json")
    value["python"] = ".".join(platform.python.split(".")[:2])
    return value


def unbound_participant(item: JsonValue) -> JsonValue:
    """Return a participant declaration without a digest bound to its run.

    Model and controlled participants have such a digest. A scripted policy
    digest names the policy, so it stays.
    """
    if isinstance(item, dict) and item.get("mode") in {"live", "controlled"}:
        return {key: value for key, value in item.items() if key != "policy_digest"}
    return item


def declared_inputs(spec: ExecutionSpec) -> tuple[ExecutionSpec, Schedule | None]:
    """Return the spec and schedule that the run manifest keeps for `spec`."""
    stored, schedule, _ = split(spec)
    if schedule is None:
        return spec, None
    return ExecutionSpec.model_validate_json(canonical_bytes(stored)), schedule


@cache
def installed_platform() -> PlatformIdentity:
    """Measure platform source bytes and record installed dependency versions.

    A process measures them once: the code that it loaded does not change.
    """
    root = Path(__file__).parent
    identity = measure_source_root(SourceRoot("platform", "mase", root))
    versions = {
        name: importlib.metadata.version(name)
        for name in ("mase", "pydantic", "httpx", "rfc8785")
    }
    return PlatformIdentity(
        version=versions["mase"],
        python=platform.python_version(),
        implementation=platform.python_implementation(),
        package_digest=identity.digest,
        dependencies=versions,
    )
