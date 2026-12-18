"""Report declaration errors with a fixed explanation and a declared subject.

An authoring error comes from the author's own declaration: the spec, the
custom actions, and their arguments. Its subject is a name from that
declaration, such as a participant, a record, or a right. `run.json` keeps
the same names, so MASE can print and store the message. Provider text,
callback messages, and participant content never become a subject.
"""

from enum import StrEnum


class AuthoringReason(StrEnum):
    UNDECLARED_RIGHT = "undeclared_right"
    UNDECLARED_READ = "undeclared_read"
    ABSENT_READ = "absent_read"
    MISSING_PAYER = "missing_payer"
    WORKER_PAYER = "worker_payer"
    PORTABLE_SCHEMA = "portable_schema"
    SOURCE_ENTRIES = "source_entries"
    DATA_PATH = "data_path"
    DECLARATION_SIZE = "declaration_size"
    SHOWN_TOOL_NAME = "shown_tool_name"
    ARGUMENT_NAME = "argument_name"


_EXPLANATIONS: dict[AuthoringReason, str] = {
    AuthoringReason.UNDECLARED_RIGHT: (
        "A record right names no built-in action and no registered custom "
        "action. Register the custom action or correct the right"
    ),
    AuthoringReason.UNDECLARED_READ: (
        "A custom action read a record that its reads do not declare. Add the "
        "record to the reads of the action"
    ),
    AuthoringReason.ABSENT_READ: (
        "A custom action declares a read of a record that the spec does not "
        "declare. Declare the record or correct the reads"
    ),
    AuthoringReason.MISSING_PAYER: (
        "The run declares shared budgets, so each model participant needs a "
        "payer. Set payer= on the participant or add it to a SharedBudget"
    ),
    AuthoringReason.WORKER_PAYER: (
        "A model worker needs a shared budget with the participants that can "
        "start it. Declare a SharedBudget for them"
    ),
    AuthoringReason.SOURCE_ENTRIES: (
        "The project folder holds too many entries for source capture. Add "
        "the named folder to Project(exclude=...) or select a narrower "
        "Project.path"
    ),
    AuthoringReason.DATA_PATH: (
        "A Project data or exclude path must be a relative path inside the "
        "project folder, without links. A data path must exist"
    ),
    AuthoringReason.DECLARATION_SIZE: (
        "A part of the spec exceeds the size that one evidence record can "
        "hold. Name repeated participants through a group, or move large "
        "text into project data"
    ),
    AuthoringReason.SHOWN_TOOL_NAME: (
        "view.words gives a built-in tool the name of a custom action, so the "
        "model would see two tools with one name. Choose another word or "
        "rename the custom action"
    ),
    AuthoringReason.ARGUMENT_NAME: (
        "A custom action declares an argument with the name that its tool "
        "gives to the target or to the expected version. Rename the argument, "
        "or choose another word in view.words"
    ),
    AuthoringReason.PORTABLE_SCHEMA: (
        "A custom action argument model uses JSON Schema features that some "
        "providers reject. Use one object model with typed fields"
    ),
}


def explanation(reason: AuthoringReason) -> str:
    """Return the fixed explanation of a reason, without a subject."""
    return _EXPLANATIONS[reason]


class AuthoringError(ValueError):
    """Report a declaration error with a fixed explanation and a declared subject."""

    def __init__(self, reason: AuthoringReason, subject: str | None = None) -> None:
        self.reason = reason
        self.subject = subject
        text = explanation(reason)
        super().__init__(f"{text} ({subject})." if subject else f"{text}.")
