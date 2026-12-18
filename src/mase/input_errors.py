"""Describe expected operator input failures with fixed, safe guidance."""

from enum import StrEnum
from typing import Self


class InputReason(StrEnum):
    INVALID_SPEC = "invalid_spec"
    INVALID_JSON = "invalid_json"
    INVALID_POLICIES = "invalid_policies"
    POLICY_IDENTITY = "policy_identity"
    POLICY_DIGEST = "policy_digest"
    PARTICIPANT_MODE = "participant_mode"
    INPUT_MISSING = "input_missing"
    OUTPUT_EXISTS = "output_exists"
    INSPECTION_DIRECTORY = "inspection_directory"
    TRACE_LIMIT = "trace_limit"
    TRACE_OFFSET = "trace_offset"
    CONTENT_LIMIT = "content_limit"
    LOGICAL_ROUND = "logical_round"
    CONTROL_DIRECTORY = "control_directory"
    STORAGE_SYMLINK = "storage_symlink"
    EXECUTION_STORAGE = "execution_storage"
    DATABASE_FILE = "database_file"
    EXECUTION_NOT_STOPPED = "execution_not_stopped"
    EXECUTION_NOT_FROZEN = "execution_not_frozen"
    STOP_REASON = "stop_reason"
    PLATFORM_MISMATCH = "platform_mismatch"
    NO_ACCOUNTING = "no_accounting"
    NO_WORLD_EVIDENCE = "no_world_evidence"
    OUTPUT_PARENT_MISSING = "output_parent_missing"
    RUN_FORMAT = "run_format"


_MESSAGES: dict[InputReason, str] = {
    InputReason.NO_ACCOUNTING: (
        "The run has no model participants, so it has no accounting log. Use "
        "mase verify-run to check its evidence."
    ),
    InputReason.NO_WORLD_EVIDENCE: (
        "The run folder has no exported world log. The run stopped before its "
        "world started, or it is paused or still running. Read its state with "
        "mase status."
    ),
    InputReason.OUTPUT_PARENT_MISSING: (
        "The parent folder of the run folder does not exist. Create the parent "
        "folder first."
    ),
    InputReason.RUN_FORMAT: (
        "A saved file has a format that this MASE build cannot read. Read "
        "the run with the MASE build that run.json records under "
        'platform.version, or load its tables with verification="files".'
    ),
    InputReason.PLATFORM_MISMATCH: (
        "The run was produced by another platform build. Verify it with the "
        "build that run.json records under platform.package_digest, or check "
        'its evidence with mase verify-evidence or verification="evidence".'
    ),
    InputReason.INVALID_SPEC: (
        "Execution specification has an invalid schema. Check its fields, "
        "version, and limits."
    ),
    InputReason.INVALID_JSON: (
        "Use JSON with unique field names and supported values. Check the input size limit."
    ),
    InputReason.INVALID_POLICIES: (
        "Policy batches must name every participant and use valid commands "
        "within the declared limits."
    ),
    InputReason.POLICY_IDENTITY: (
        "Scripted command identity is invalid. Match each command to its "
        "participant and execution."
    ),
    InputReason.POLICY_DIGEST: (
        "Policy bytes differ from the execution specification. Use the "
        "declared policy or create a new specification."
    ),
    InputReason.PARTICIPANT_MODE: (
        "This command supports scripted participants only. Use the Python "
        "application for mixed policies."
    ),
    InputReason.INPUT_MISSING: (
        "A required local file or directory is absent. Check the supplied paths."
    ),
    InputReason.OUTPUT_EXISTS: (
        "Output directory already exists. Select a new directory to preserve "
        "the earlier run."
    ),
    InputReason.INSPECTION_DIRECTORY: (
        "Run inspection requires a regular directory. Select an existing run "
        "directory without a symlink."
    ),
    InputReason.TRACE_LIMIT: (
        "Trace limit must be between 1 and 1000. Set --limit within that range."
    ),
    InputReason.TRACE_OFFSET: (
        "Trace offset must be a nonnegative safe integer. Check --offset."
    ),
    InputReason.CONTENT_LIMIT: (
        "Content limit must be between 1 and 65536 bytes. Check --content-limit."
    ),
    InputReason.LOGICAL_ROUND: (
        "Logical round must be a nonnegative integer. Check --round."
    ),
    InputReason.CONTROL_DIRECTORY: (
        "Run control requires a private regular directory. Check its type and "
        "permissions."
    ),
    InputReason.STORAGE_SYMLINK: (
        "Run storage directory cannot be a symlink. Select the original "
        "private run directory."
    ),
    InputReason.EXECUTION_STORAGE: (
        "Run must identify exactly one execution database. Select its "
        "supported run directory."
    ),
    InputReason.DATABASE_FILE: (
        "Execution database must be a regular file. Check the saved run's storage."
    ),
    InputReason.EXECUTION_NOT_STOPPED: (
        "Export requires a stopped execution. Stop the run before exporting its world."
    ),
    InputReason.EXECUTION_NOT_FROZEN: (
        "Stop the run and export the world before using this command."
    ),
    InputReason.STOP_REASON: (
        "Stop reason must contain 1 through 256 UTF-8 bytes and exclude "
        "control characters. Supply a nonblank reason."
    ),
}


def input_message(reason: InputReason) -> str:
    """Return fixed guidance without including input values or exception text."""
    return _MESSAGES[reason]


class InputError(ValueError):
    """Reject an expected input error while preserving ValueError compatibility.

    `detail` adds one sentence that MASE builds from checked values only.
    """

    def __init__(self, reason: InputReason, detail: str | None = None) -> None:
        self.reason = reason
        self.detail = detail
        message = input_message(reason)
        super().__init__(f"{message} {detail}" if detail else message)

    def __reduce__(self) -> tuple[type[Self], tuple[InputReason, str | None]]:
        return type(self), (self.reason, self.detail)


class RunCheckFailed(ValueError):
    """Report a failed check of a retained run folder.

    The message is a fixed sentence that names the failed check. It never
    quotes retained content, so a command line can print it.
    """


class InputFileMissing(FileNotFoundError):
    """Reject a missing input path without retaining it in the public message."""

    reason = InputReason.INPUT_MISSING

    def __init__(self) -> None:
        super().__init__(input_message(self.reason))

    def __reduce__(self) -> tuple[type[Self], tuple[()]]:
        return type(self), ()


class OutputDirectoryExists(FileExistsError):
    """Preserve an existing application directory and its exception category."""

    reason = InputReason.OUTPUT_EXISTS

    def __init__(self) -> None:
        super().__init__(input_message(self.reason))

    def __reduce__(self) -> tuple[type[Self], tuple[()]]:
        return type(self), ()
