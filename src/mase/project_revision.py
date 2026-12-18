"""Name the Git commit of a project folder and compare it with the kept files.

The archived project sources are the evidence of the code that a run used.
The commit lets a person find that code in the project history. Git runs in
the project folder, without the `GIT_` variables of the calling process, so
the repository is the one that holds the folder.
"""

import hashlib
import os
import subprocess
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from typing import Annotated

from pydantic import Field

from mase.schema_types import WireModel

GIT_TIMEOUT_SECONDS = 30
_MAX_ERROR_CHARACTERS = 240


class ProjectRevision(WireModel):
    """Name the commit of the project folder when the run started.

    `uncommitted` is true when a file that the run kept is not in the commit
    or has other bytes there. When it is false, a checkout of the commit
    holds every kept file with the same bytes.
    """

    commit: Annotated[str, Field(pattern=r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")]
    uncommitted: bool


def project_revision(
    folder: Path, files: Sequence[tuple[str, bytes]]
) -> ProjectRevision | None:
    """Return the commit of `folder` and whether `files` differ from it.

    `files` holds each kept file by its path relative to `folder`. Return
    `None` when no folder from `folder` up to the file system root holds
    `.git`, or when the repository has no commit. Raise `ValueError` when
    the folder is in a repository and Git fails.
    """
    root = folder.resolve(strict=True)
    if not any((path / ".git").exists() for path in (root, *root.parents)):
        return None
    code, head = _git(
        root, "rev-parse", "--show-prefix", "--verify", "--quiet", "HEAD^{commit}", ok=1
    )
    if code == 1:
        return None
    prefix, _, raw_commit = head.rstrip(b"\n").rpartition(b"\n")
    commit = raw_commit.decode()
    members = tuple(
        (prefix + os.fsencode(name), _blob_name(content, len(commit)))
        for name, content in files
    )
    return _revision(root, commit, members)


@lru_cache(maxsize=8)
def _revision(
    root: Path, commit: str, members: tuple[tuple[bytes, str], ...]
) -> ProjectRevision:
    """Reuse Git's answer only when the commit, paths and file hashes match."""
    requests = b"".join(commit.encode() + b":" + path + b"\n" for path, _ in members)
    _, answers = _git(
        root,
        "cat-file",
        "--batch-check=%(objectname) %(objecttype)",
        stdin=requests,
    )
    lines = answers.splitlines()
    if len(lines) != len(members):
        raise ValueError("Git did not answer for every kept project file")
    uncommitted = any(
        line != blob.encode() + b" blob"
        for line, (_, blob) in zip(lines, members, strict=True)
    )
    return ProjectRevision(commit=commit, uncommitted=uncommitted)


def _blob_name(content: bytes, length: int) -> str:
    """Return the Git object name of a file with these bytes."""
    data = b"blob %d\0" % len(content) + content
    if length == 64:
        return hashlib.sha256(data).hexdigest()
    return hashlib.sha1(data, usedforsecurity=False).hexdigest()


def _git(
    root: Path, *arguments: str, ok: int = 0, stdin: bytes = b""
) -> tuple[int, bytes]:
    """Run Git in `root` and return its exit code and output.

    Raise `ValueError` when Git fails with a code other than 0 or `ok`.
    """
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    try:
        result = subprocess.run(
            ["git", *arguments],
            cwd=root,
            env=environment,
            input=stdin,
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ValueError(
            "The project folder is in a Git repository, but MASE cannot find "
            "the git command"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError(
            f"Git did not answer in {GIT_TIMEOUT_SECONDS} seconds in the project folder"
        ) from exc
    if result.returncode not in {0, ok}:
        message = result.stderr.decode(errors="replace").strip()
        raise ValueError(
            "The project folder is in a Git repository, but "
            f"`git {arguments[0]}` failed: {message[:_MAX_ERROR_CHARACTERS]}"
        )
    return result.returncode, result.stdout
