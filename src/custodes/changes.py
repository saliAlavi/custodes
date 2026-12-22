"""Which files changed in a git work tree: ``--changed-only`` and ``--base`` (ADR 0025).

Incremental runs audit only the files a change touched, so that a pull request is gated on
the code it adds or modifies, not on everything already in the repository.

* ``--changed-only`` compares the work tree with ``HEAD``: staged, unstaged and untracked
  files (not ignored ones).
* ``--base REF`` compares the work tree with the merge base of ``REF`` and ``HEAD``: what the
  branch changed since it left ``REF``, together with the changes not yet committed, but not
  what ``REF`` gained since then.

A renamed or copied file counts under its new name; a deleted file is not listed (there is
nothing left to audit).  git runs as a subprocess with an argument list (no shell), in the
directory given, with ``GIT_OPTIONAL_LOCKS=0`` so that reading never writes the index, and
``LC_ALL=C`` so that its messages are the same everywhere.  Every failure is a
:class:`~custodes.errors.ChangeSetError` with a message that says what to do.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from custodes.errors import ChangeSetError

__all__ = ["CHANGED_ONLY_BASE", "ChangedFiles", "changed_files"]

CHANGED_ONLY_BASE: Final = "HEAD"
"""The ref that ``--changed-only`` compares with."""

_GIT_TIMEOUT_S: Final = 120.0
"""Longest a single git command may take."""

_KEPT_STATUSES: Final = frozenset("AMTUCR")
"""``git diff --name-status`` letters of files that exist after the change (``D``: deleted,
``X``/``B``: unknown or broken pairs, are left out)."""


@dataclass(frozen=True)
class ChangedFiles:
    """The files changed relative to a base commit.

    Attributes:
        base: The ref as given (``HEAD`` for ``--changed-only``).
        merge_base: The full id of the commit compared with.
        root: The top level of the work tree.
        files: The changed files that exist, as resolved absolute paths.
        deleted: How many files the change deleted.
    """

    base: str
    merge_base: str
    root: Path
    files: frozenset[Path]
    deleted: int = 0

    def contains(self, path: Path) -> bool:
        """Whether ``path`` (as written, relative to the current directory) is a changed file."""
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError):  # a symbolic link loop: not a changed file
            return False
        return resolved in self.files


def changed_files(base: str | None = None, *, cwd: Path | None = None) -> ChangedFiles:
    """The files changed in the work tree that contains ``cwd`` (default: the current directory).

    Args:
        base: ``None`` for ``--changed-only`` (compare with ``HEAD``), else the ref of
            ``--base`` (compare with its merge base with ``HEAD``).
        cwd: A directory inside the work tree.

    Raises:
        ChangeSetError: if git is missing or fails, ``cwd`` is not inside a work tree, the ref
            does not name a commit (or starts with ``-``), the repository has no commits yet,
            or ``base`` and ``HEAD`` have no common ancestor.
    """
    directory = Path.cwd() if cwd is None else cwd
    if base is not None and (not base or base.startswith("-")):
        raise ChangeSetError(f"`{base}` is not a git ref (a ref cannot be empty or start with `-`)")
    inside = _git(["rev-parse", "--is-inside-work-tree"], directory, check=False)
    if inside.returncode != 0 or inside.stdout.strip() != b"true":
        said = _last_line(inside.stderr)
        raise ChangeSetError(
            f"not inside a git work tree: `{directory}` (--changed-only and --base compare "
            "files with git; run Custodes inside the repository)"
            + (f"; git: {said}" if said else "")
        )
    root = Path(_text(_git(["rev-parse", "--show-toplevel"], directory).stdout).strip())
    head = _commit("HEAD", root)
    if head is None:
        raise ChangeSetError(
            "the repository has no commits yet, so there is nothing to compare with; commit "
            "first, or audit without --changed-only and --base"
        )
    if base is None:
        ref, merge_base = CHANGED_ONLY_BASE, head
    else:
        ref = base
        commit = _commit(base, root)
        if commit is None:
            raise ChangeSetError(
                f"git ref `{base}` does not exist or is not a commit (in a shallow clone, fetch "
                "it first; with actions/checkout, set `fetch-depth: 0`)"
            )
        found = _git(["merge-base", commit, head], root, check=False)
        if found.returncode != 0:
            raise ChangeSetError(f"`{base}` and HEAD have no common ancestor")
        merge_base = _text(found.stdout).strip()
    listed = _git(["diff", "--name-status", "-z", "--find-renames", merge_base, "--"], root)
    changed, deleted = _parse_name_status(listed.stdout)
    untracked = _git(["ls-files", "--others", "--exclude-standard", "-z", "--"], root)
    changed.extend(_text(name) for name in untracked.stdout.split(b"\0") if name)
    files = frozenset(_resolved(root / name) for name in changed if os.path.lexists(root / name))
    return ChangedFiles(base=ref, merge_base=merge_base, root=root, files=files, deleted=deleted)


def _parse_name_status(output: bytes) -> tuple[list[str], int]:
    """The paths that exist after the change, and the number of deleted files, from
    ``git diff --name-status -z`` (``R``/``C`` entries carry the old and the new path)."""
    fields = output.split(b"\0")
    kept: list[str] = []
    deleted = 0
    index = 0
    while index < len(fields) and fields[index]:
        status = _text(fields[index])
        letter = status[:1]
        if letter in {"R", "C"}:
            kept.append(_text(fields[index + 2]))
            index += 3
            continue
        if letter == "D":
            deleted += 1
        elif letter in _KEPT_STATUSES:
            kept.append(_text(fields[index + 1]))
        index += 2
    return kept, deleted


def _commit(ref: str, root: Path) -> str | None:
    """The full id of the commit ``ref`` names, or ``None`` if it names none."""
    found = _git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], root, check=False)
    if found.returncode != 0:
        return None
    return _text(found.stdout).strip() or None


def _resolved(path: Path) -> Path:
    try:
        return path.resolve()
    except (OSError, RuntimeError):  # a symbolic link loop: keep the path as it is
        return Path(os.path.abspath(path))


def _text(raw: bytes) -> str:
    """git's bytes as a path string (undecodable bytes kept, as ``os.fsdecode`` does)."""
    return os.fsdecode(raw)


def _git(
    arguments: Sequence[str], cwd: Path, *, check: bool = True
) -> subprocess.CompletedProcess[bytes]:
    """Run ``git ARGUMENTS`` in ``cwd`` (no shell) and return its result.

    Raises:
        ChangeSetError: if git cannot be started, takes too long, or (with ``check``) fails.
    """
    command = ["git", *arguments]
    environment = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C", "LANGUAGE": ""}
    try:
        completed = subprocess.run(
            command,
            cwd=cwd,
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ChangeSetError(
            "git is not installed or not on PATH (--changed-only and --base need it)"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise ChangeSetError(
            f"`git {' '.join(arguments)}` did not finish within {_GIT_TIMEOUT_S:g} s"
        ) from exc
    except OSError as exc:
        raise ChangeSetError(f"cannot run git: {exc.strerror or exc}") from exc
    if check and completed.returncode != 0:
        reason = _last_line(completed.stderr) or f"exit code {completed.returncode}"
        raise ChangeSetError(f"`git {' '.join(arguments)}` failed: {reason}")
    return completed


def _last_line(raw: bytes) -> str:
    """The last non-empty line git wrote (its error message), or ``""``."""
    lines = [line.strip() for line in _text(raw).splitlines() if line.strip()]
    return lines[-1] if lines else ""
