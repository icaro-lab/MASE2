"""Compare two versions of a document line by line.

The analysis tables count the changed lines and the reports write the diff;
both use these functions, so they agree.
"""

from difflib import SequenceMatcher, unified_diff


def line_changes(before: str, after: str) -> tuple[int, int]:
    """Return the lines that a new version adds and removes."""
    added = removed = 0
    for tag, old_start, old_end, new_start, new_end in SequenceMatcher(
        a=before.splitlines(keepends=True), b=after.splitlines(keepends=True)
    ).get_opcodes():
        if tag in {"insert", "replace"}:
            added += new_end - new_start
        if tag in {"delete", "replace"}:
            removed += old_end - old_start
    return added, removed


def document_diff(before: str, after: str, name: str, version: int) -> str:
    lines = unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=f"{name}@{version - 1}",
        tofile=f"{name}@{version}",
    )
    result: list[str] = []
    for line in lines:
        result.append(
            line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
        )
    return "".join(result)
