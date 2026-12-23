"""Run the examples of a Markdown document and compare them with what the document shows.

The manual promises that every output it shows came from running the command shown.  This
module checks that promise; ``tests/test_manual.py`` runs it on the user documents.  Run it on
any Markdown file with ``uv run python tests/manual_examples.py FILE...``.

Directives are HTML comments on their own line, just before a fenced block (GitHub does not
render them; only blank lines may come between the comment and the block):

``<!-- file: PATH -->``
    The next block is the whole content of ``PATH``, relative to the repository root.
``<!-- excerpt: PATH -->``
    The next block is a contiguous part of ``PATH``; a line ``...`` stands for any lines.
``<!-- cwd: DIR -->``
    The next ``console`` block runs in ``DIR`` (default: the repository root).
``<!-- not-run: REASON -->``
    The next ``console`` block is not run, and ``REASON`` says why (for example, it needs an
    API key).  Every other ``console`` block runs.

In a ``console`` block, a line that starts with ``$ `` is a command (a trailing ``\\``
continues it on the next line), and the lines up to the next command are its expected output.
``$ echo $?`` prints the exit code of the command before it.  In expected output, and in an
excerpt, a line that is only ``...`` stands for any number of lines, none included.

A command may start with ``NAME=value`` assignments and must then be ``custodes`` or
``python``, which run from this environment.  It may end with ``< FILE``, which gives it
``FILE`` (relative to the block's directory) as its standard input; otherwise its standard
input is empty.  No shell is involved, so pipes and every other redirection are refused.  Commands run with stdout and stderr merged, ``COLUMNS=80``, no colour, and a
temporary ``HOME`` without LLM credentials, so no example can reach a paid API.

Before output is compared, both sides are normalised.  Trailing spaces are removed, runs of
spaces and runs of ``─`` become one, and timings become ``<time>``: the ``ms`` column of the
Engine 1 table, ``Wall time``, and the JSON fields ``elapsed_ms``, ``elapsed_s`` and
``wall_time_s``.  File blocks and excerpts are compared exactly (trailing spaces aside).
"""

from __future__ import annotations

import difflib
import os
import re
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WILDCARD = "..."
COMMAND_TIMEOUT_S = 900

_DIRECTIVE = re.compile(r"<!--\s*(file|excerpt|cwd|not-run):\s*(.*?)\s*-->")
_FENCE = re.compile(r"(\s*)(`{3,}|~{3,})\s*([^\s`]*)[^`]*")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_SHELL_SYNTAX = frozenset({"|", "||", "&&", ";", "&", ">", ">>", "<", "2>", "2>&1"})
_TIMINGS = (
    (re.compile(r"\b(SAT|UNSAT|UNKNOWN)( +)\d+\.\d\b"), r"\1\2<time>"),
    (re.compile(r"(Wall time\W+)\d+(?:\.\d+)? s\b"), r"\1<time> s"),
    (re.compile(r'("(?:elapsed_ms|elapsed_s|wall_time_s)":\s*)-?[0-9.eE+-]+'), r"\1<time>"),
)
_CREDENTIAL_PREFIXES = ("CUSTODES_", "ANTHROPIC_", "OPENAI_", "CLAUDE_")
_DROPPED = frozenset({"COLUMNS", "LINES", "FORCE_COLOR", "PYTHONPATH", "PYTHONSTARTUP"})


@dataclass(frozen=True)
class Fence:
    """A fenced block of a Markdown document, with the directives just before it."""

    info: str
    lines: tuple[str, ...]
    line: int
    directives: dict[str, str]


@dataclass
class Outcome:
    """What checking one or more documents found."""

    commands: int = 0
    files: int = 0
    not_run: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)


def fences(text: str, failures: list[str], name: str) -> list[Fence]:
    """The fenced blocks of ``text``; misplaced directives are reported in ``failures``."""
    lines = text.splitlines()
    found: list[Fence] = []
    pending: dict[str, str] = {}
    pending_line = 0
    index = 0
    while index < len(lines):
        line = lines[index]
        directive = _DIRECTIVE.fullmatch(line.strip())
        if directive:
            if directive.group(1) in pending:
                failures.append(f"{name}:{index + 1}: `{directive.group(1)}` given twice")
            pending[directive.group(1)] = directive.group(2)
            pending_line = index + 1
            index += 1
            continue
        fence = _FENCE.fullmatch(line)
        if fence:
            indent, marker, info = fence.groups()
            body: list[str] = []
            index += 1
            while index < len(lines) and not _closes(lines[index], marker):
                body.append(lines[index][len(indent) :] if lines[index].startswith(indent) else "")
                index += 1
            found.append(Fence(info, tuple(body), index - len(body), pending))
            pending = {}
            index += 1
            continue
        if pending and line.strip():
            failures.append(f"{name}:{pending_line}: a directive must come just before a block")
            pending = {}
        index += 1
    if pending:
        failures.append(f"{name}:{pending_line}: a directive must come just before a block")
    return found


def _closes(line: str, marker: str) -> bool:
    stripped = line.strip()
    return len(stripped) >= len(marker) and set(stripped) == {marker[0]}


def normalise(line: str) -> str:
    """``line`` as output is compared: no trailing spaces, single spaces, timings masked."""
    line = line.rstrip()
    for pattern, replacement in _TIMINGS:
        line = pattern.sub(replacement, line)
    line = re.sub("─+", "─", line)
    return re.sub(" {2,}", " ", line)


def matches(
    expected: Sequence[str], actual: Sequence[str], same: Callable[[str], str] = normalise
) -> bool:
    """Whether ``actual`` is ``expected``, where an expected line ``...`` stands for any lines."""
    wanted = [None if line.strip() == WILDCARD else same(line) for line in expected]
    got = [same(line) for line in actual]
    reachable = [True] + [False] * len(got)
    for line in wanted:
        step = [False] * (len(got) + 1)
        if line is None:
            seen = False
            for position, ok in enumerate(reachable):
                seen = seen or ok
                step[position] = seen
        else:
            for position in range(len(got)):
                if reachable[position] and got[position] == line:
                    step[position + 1] = True
        reachable = step
    return reachable[-1]


def _trimmed(lines: Sequence[str]) -> list[str]:
    result = list(lines)
    while result and not result[-1].strip():
        result.pop()
    while result and not result[0].strip():
        result.pop(0)
    return result


def _diff(expected: Sequence[str], actual: Sequence[str]) -> str:
    lines = difflib.unified_diff(
        [normalise(line) for line in expected],
        [normalise(line) for line in actual],
        "shown",
        "actual",
        lineterm="",
    )
    return "\n".join(list(lines)[:120])


def _environment(home: Path) -> dict[str, str]:
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(_CREDENTIAL_PREFIXES) and name not in _DROPPED
    }
    environment.update(
        HOME=str(home),
        XDG_CONFIG_HOME=str(home / ".config"),
        COLUMNS="80",
        NO_COLOR="1",
        PYTHONDONTWRITEBYTECODE="1",
    )
    return environment


@dataclass(frozen=True)
class Command:
    """One ``$`` command of a console block, ready to run without a shell."""

    argv: list[str]
    assignments: dict[str, str]
    stdin: str | None


def _command(command: str) -> Command:
    words = shlex.split(command)
    stdin: str | None = None
    if len(words) >= 3 and words[-2] == "<" and words[-1] not in _SHELL_SYNTAX:
        stdin = words[-1]
        words = words[:-2]
    refused = [word for word in words if word in _SHELL_SYNTAX]
    if refused:
        raise ValueError(f"shell syntax is not supported: {refused[0]!r}")
    assignments: dict[str, str] = {}
    while words and _ASSIGNMENT.match(words[0]):
        name, value = words.pop(0).split("=", 1)
        assignments[name] = value
    if not words:
        raise ValueError("no command")
    program, *arguments = words
    if program == "custodes":
        return Command(
            [str(Path(sys.executable).parent / "custodes"), *arguments], assignments, stdin
        )
    if program == "python":
        return Command([sys.executable, *arguments], assignments, stdin)
    raise ValueError(f"only `custodes` and `python` commands run, not {program!r}")


def _commands(fence: Fence) -> list[tuple[int, str, list[str]]]:
    """``(line, command, expected output)`` for each ``$`` command of a console block."""
    commands: list[tuple[int, str, list[str]]] = []
    index = 0
    while index < len(fence.lines):
        line = fence.lines[index]
        if not line.startswith("$ "):
            if commands:
                commands[-1][2].append(line)
            index += 1
            continue
        start = fence.line + 1 + index
        command = line[2:]
        while command.endswith("\\") and index + 1 < len(fence.lines):
            index += 1
            command = command[:-1] + " " + fence.lines[index].strip()
        commands.append((start, command, []))
        index += 1
    return commands


def _check_console(fence: Fence, name: str, home: Path, outcome: Outcome) -> None:
    commands = _commands(fence)
    first = next((line for line in fence.lines if line.strip()), "")
    if not first.startswith("$ "):
        outcome.failures.append(f"{name}:{fence.line}: a console block must start with a command")
        return
    cwd = REPO_ROOT / fence.directives.get("cwd", ".")
    if not cwd.is_dir():
        outcome.failures.append(f"{name}:{fence.line}: no directory {cwd}")
        return
    environment = _environment(home)
    last_code: int | None = None
    for line, command, expected in commands:
        expected = _trimmed(expected)
        if command.strip() == "echo $?":
            shown = expected[0].strip() if len(expected) == 1 else "?"
            if last_code is None or shown != str(last_code):
                outcome.failures.append(
                    f"{name}:{line}: the exit code shown is {shown}, the real one {last_code}"
                )
            continue
        try:
            parsed = _command(command)
        except ValueError as error:
            outcome.failures.append(f"{name}:{line}: `{command}`: {error}")
            return
        stdin = ""
        if parsed.stdin is not None:
            source = cwd / parsed.stdin
            if not source.is_file():
                outcome.failures.append(f"{name}:{line}: `{command}`: no file {source}")
                return
            stdin = source.read_text(encoding="utf-8")
        try:
            completed = subprocess.run(
                parsed.argv,
                cwd=cwd,
                env={**environment, **parsed.assignments},
                input=stdin,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=COMMAND_TIMEOUT_S,
                check=False,
            )
        except subprocess.TimeoutExpired:
            outcome.failures.append(f"{name}:{line}: `{command}` ran over {COMMAND_TIMEOUT_S} s")
            return
        outcome.commands += 1
        last_code = completed.returncode
        actual = _trimmed(completed.stdout.splitlines())
        if not matches(expected, actual):
            outcome.failures.append(
                f"{name}:{line}: the output of `{command}` differs from the one shown\n"
                + _diff(expected, actual)
            )


def _check_file(fence: Fence, name: str, outcome: Outcome) -> None:
    kind = "file" if "file" in fence.directives else "excerpt"
    path = REPO_ROOT / fence.directives[kind]
    if not path.is_file():
        outcome.failures.append(f"{name}:{fence.line}: no file {fence.directives[kind]}")
        return
    content = path.read_text(encoding="utf-8").splitlines()
    shown = list(fence.lines)
    exact = str.rstrip
    if kind == "file":
        same = [exact(line) for line in shown] == [exact(line) for line in content]
    else:
        same = matches([WILDCARD, *shown, WILDCARD], content, exact)
    outcome.files += 1
    if not same:
        outcome.failures.append(
            f"{name}:{fence.line}: the block differs from {kind} {fence.directives[kind]}"
        )


def check(paths: Sequence[Path]) -> Outcome:
    """Check every example of the Markdown files ``paths`` (see the module docstring)."""
    outcome = Outcome()
    with tempfile.TemporaryDirectory(prefix="custodes-manual-") as directory:
        home = Path(directory)
        for path in paths:
            name = path.name
            for fence in fences(path.read_text(encoding="utf-8"), outcome.failures, name):
                keys = set(fence.directives)
                if fence.info == "console":
                    if keys & {"file", "excerpt"}:
                        outcome.failures.append(f"{name}:{fence.line}: a console block is no file")
                    elif "not-run" in keys:
                        reason = fence.directives["not-run"]
                        if not reason:
                            outcome.failures.append(f"{name}:{fence.line}: not-run needs a reason")
                        outcome.not_run.append(f"{name}:{fence.line}: {reason}")
                    else:
                        _check_console(fence, name, home, outcome)
                elif keys & {"cwd", "not-run"}:
                    outcome.failures.append(
                        f"{name}:{fence.line}: `cwd` and `not-run` apply to console blocks only"
                    )
                elif keys & {"file", "excerpt"}:
                    if {"file", "excerpt"} <= keys:
                        outcome.failures.append(f"{name}:{fence.line}: both file and excerpt")
                    else:
                        _check_file(fence, name, outcome)
    return outcome


@dataclass(frozen=True)
class IndexRow:
    """A row of ``docs/examples/README.md``: a command, its folder, and a text it must show."""

    folder: Path
    command: str
    text: str
    line: int


_INDEX_ROW = re.compile(r"\|[^|]*\| \[[^\]]*\]\(([^)]+)\) \| `([^`]+)` \| `([^`]+)` \|")


def index_rows(path: Path) -> list[IndexRow]:
    """The rows ``| situation | [folder](folder) | `command` | `text` |`` of ``path``."""
    lines = path.read_text(encoding="utf-8").splitlines()
    return [
        IndexRow(path.parent / match[1], match[2], match[3], number)
        for number, line in enumerate(lines, start=1)
        if (match := _INDEX_ROW.fullmatch(line.strip()))
    ]


def check_row(row: IndexRow) -> list[str]:
    """Run the command of ``row`` in its folder; what is wrong, if anything.

    Line breaks count as spaces, because reports are wrapped to 80 columns.
    """
    if not row.folder.is_dir():
        return [f"line {row.line}: no folder {row.folder}"]
    try:
        parsed = _command(row.command)
    except ValueError as error:
        return [f"line {row.line}: `{row.command}`: {error}"]
    with tempfile.TemporaryDirectory(prefix="custodes-manual-") as home:
        completed = subprocess.run(
            parsed.argv,
            cwd=row.folder,
            env={**_environment(Path(home)), **parsed.assignments},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=COMMAND_TIMEOUT_S,
            check=False,
        )
    if row.text in " ".join(completed.stdout.split()):
        return []
    return [f"line {row.line}: `{row.command}` does not show `{row.text}`:\n{completed.stdout}"]


def main(arguments: Sequence[str]) -> int:
    """Check the files named in ``arguments``; print a summary; 1 if anything differs."""
    if not arguments:
        print("usage: python tests/manual_examples.py FILE.md...", file=sys.stderr)
        return 2
    outcome = check([Path(argument) for argument in arguments])
    for failure in outcome.failures:
        print(f"FAIL {failure}\n")
    for skipped in outcome.not_run:
        print(f"not run: {skipped}")
    print(
        f"{outcome.commands} commands run, {outcome.files} files compared, "
        f"{len(outcome.not_run)} blocks not run, {len(outcome.failures)} failures"
    )
    return 1 if outcome.failures else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
