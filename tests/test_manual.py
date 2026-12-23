"""The user documentation shows real output and links only to things that exist.

The README, the manual and the guide for AI agents promise that every output they show came
from running the command shown; ``tests/manual_examples.py`` runs their examples and compares.
Each row of ``docs/examples/README.md`` is run too.  The first tests here check that
checker on small documents, so that it cannot pass a wrong example.  The link test resolves
every relative link and ``#anchor`` of the user documents, and the links to this repository's
files on GitHub, which the plugin uses.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import custodes
from manual_examples import REPO_ROOT, IndexRow, check, check_row, index_rows, matches, normalise

BLOB = "https://github.com/saliAlavi/custodes/blob/main/"
USER_DOCUMENTS = (
    "README.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "docs/MANUAL.md",
    "docs/AI_AGENTS.md",
    "docs/examples/README.md",
    "examples/README.md",
    "docs/REFERENCE.md",
    "docs/USAGE.md",
    "plugins/custodes/README.md",
    "plugins/custodes/skills/audit-specs/SKILL.md",
    "plugins/custodes/skills/audit-specs/findings.md",
    "plugins/custodes/skills/audit-tests/SKILL.md",
)


def _document(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "doc.md"
    path.write_text(text, encoding="utf-8")
    return path


VERSION_BLOCK = (
    f"```console\n$ custodes --version\ncustodes {custodes.__version__}\n$ echo $?\n0\n```\n"
)


def test_the_checker_accepts_a_true_example(tmp_path: Path) -> None:
    outcome = check([_document(tmp_path, VERSION_BLOCK)])
    assert outcome.failures == []
    assert outcome.commands == 1


def test_the_checker_reports_a_wrong_output_and_a_wrong_exit_code(tmp_path: Path) -> None:
    wrong = VERSION_BLOCK.replace(custodes.__version__, "9.9.9").replace("\n0\n", "\n1\n")
    outcome = check([_document(tmp_path, wrong)])
    assert len(outcome.failures) == 2
    assert "differs from the one shown" in outcome.failures[0]
    assert "the exit code shown is 1, the real one 0" in outcome.failures[1]


def test_a_console_block_runs_unless_it_says_why_not(tmp_path: Path) -> None:
    unexplained = "<!-- not-run: -->\n" + VERSION_BLOCK
    assert check([_document(tmp_path, unexplained)]).failures != []
    explained = "<!-- not-run: needs an API key -->\n" + VERSION_BLOCK
    outcome = check([_document(tmp_path, explained)])
    assert outcome.failures == []
    assert outcome.commands == 0
    assert outcome.not_run == ["doc.md:2: needs an API key"]


def test_shell_syntax_and_other_programs_are_refused(tmp_path: Path) -> None:
    for command in ("custodes --version | head -1", "ls examples"):
        block = f"```console\n$ {command}\ncustodes\n```\n"
        (failure,) = check([_document(tmp_path, block)]).failures
        assert "not supported" in failure or "only `custodes` and `python`" in failure


def test_a_command_can_read_a_file_on_its_standard_input_and_nothing_else(
    tmp_path: Path,
) -> None:
    (tmp_path / "event.json").write_text('{"tool": "Edit"}\n', encoding="utf-8")
    upper = "python -c 'import sys; print(sys.stdin.read().upper(), end=\"\")'"
    shown = f'```console\n$ {upper} < event.json\n{{"TOOL": "EDIT"}}\n```\n'
    outcome = check([_document(tmp_path, f"<!-- cwd: {tmp_path} -->\n{shown}")])
    assert outcome.failures == []
    assert outcome.commands == 1
    for refused in (f"{upper} < event.json extra", f"{upper} < a.json < b.json", f"{upper} <"):
        block = f"<!-- cwd: {tmp_path} -->\n```console\n$ {refused}\nx\n```\n"
        (failure,) = check([_document(tmp_path, block)]).failures
        assert "not supported" in failure
    missing = f"<!-- cwd: {tmp_path} -->\n```console\n$ {upper} < absent.json\nx\n```\n"
    (failure,) = check([_document(tmp_path, missing)]).failures
    assert "absent.json" in failure


def test_a_file_block_must_be_the_file(tmp_path: Path) -> None:
    content = (REPO_ROOT / "examples" / "withdraw.py").read_text(encoding="utf-8")
    shown = f"<!-- file: examples/withdraw.py -->\n```python\n{content}```\n"
    assert check([_document(tmp_path, shown)]).failures == []
    edited = shown.replace("amount <= balance", "amount < balance", 1)
    (failure,) = check([_document(tmp_path, edited)]).failures
    assert "differs from file examples/withdraw.py" in failure
    excerpt = "<!-- excerpt: examples/withdraw.py -->\n```python\n...\n    return balance\n```\n"
    assert check([_document(tmp_path, excerpt)]).failures == []


def test_a_directive_must_come_just_before_its_block(tmp_path: Path) -> None:
    stray = "<!-- cwd: examples -->\nSome prose.\n\n" + VERSION_BLOCK
    (failure,) = check([_document(tmp_path, stray)]).failures
    assert "must come just before a block" in failure


def test_a_wildcard_line_stands_for_any_lines_and_nothing_else() -> None:
    assert matches(["a", "...", "d"], ["a", "b", "c", "d"])
    assert matches(["a", "...", "b"], ["a", "b"])
    assert matches(["..."], [])
    assert not matches(["a", "...", "d"], ["a", "b", "c"])
    assert not matches(["a", "b"], ["a", "b", "c"])


def test_timings_and_table_widths_are_masked() -> None:
    narrow = "    vacuous_precondition   SAT      1.8   x > 0"
    wide = "    vacuous_precondition   SAT     12.3   x > 0"
    assert normalise(narrow) == normalise(wide)
    assert normalise("Wall time    3.2 s") == normalise("Wall time    40.0 s")
    assert normalise('"elapsed_ms": 1.25,') == normalise('"elapsed_ms": 30.5,')
    assert normalise("MKS 0.38 (3/8)") != normalise("MKS 0.88 (7/8)")


EXAMPLE_INDEX = REPO_ROOT / "docs" / "examples" / "README.md"


def test_the_index_checker_reports_a_missing_text_folder_and_command(tmp_path: Path) -> None:
    (tmp_path / "here").mkdir()
    rows = "| Situation | [here](here) | `{command}` | `{text}` |\n"

    def failures(command: str, text: str) -> list[str]:
        index = _document(tmp_path, rows.format(command=command, text=text))
        (row,) = index_rows(index)
        return check_row(row)

    assert failures("custodes --version", f"custodes {custodes.__version__}") == []
    (failure,) = failures("custodes --version", "custodes 9.9.9")
    assert "does not show `custodes 9.9.9`" in failure
    (failure,) = failures("ls", "x")
    assert "only `custodes` and `python`" in failure
    missing = _document(tmp_path, "| S | [gone](gone) | `custodes --version` | `custodes` |\n")
    (failure,) = check_row(index_rows(missing)[0])
    assert "no folder" in failure


def test_every_table_row_of_the_example_index_is_checked() -> None:
    lines = EXAMPLE_INDEX.read_text(encoding="utf-8").splitlines()
    body = [x for x in lines if x.startswith("| ") and not x.startswith("| Situation |")]
    assert len(index_rows(EXAMPLE_INDEX)) == len(body) > 20


@pytest.mark.slow
@pytest.mark.parametrize(
    "row", index_rows(EXAMPLE_INDEX), ids=lambda row: f"{row.folder.name}-line{row.line}"
)
def test_every_example_of_the_index_shows_what_it_says(row: IndexRow) -> None:
    assert check_row(row) == []


@pytest.mark.slow
@pytest.mark.parametrize("document", ["README.md", "docs/MANUAL.md", "docs/AI_AGENTS.md"])
def test_every_example_in_the_user_documents_runs_as_shown(document: str) -> None:
    outcome = check([REPO_ROOT / document])
    assert outcome.failures == [], "\n\n".join(outcome.failures)
    assert outcome.commands > 0


_LINK = re.compile(r"(?<!\!)\[(?:[^\]\[]|\[[^\]]*\])*\]\(([^)\s]+)\)")
_HEADING = re.compile(r"(#{1,6})\s+(.*?)\s*#*\s*$")


def _prose(text: str) -> list[str]:
    """The lines of ``text`` outside fenced code blocks."""
    lines: list[str] = []
    marker = ""
    for line in text.splitlines():
        stripped = line.strip()
        fence = re.match(r"(`{3,}|~{3,})", stripped)
        if marker:
            if fence and set(stripped) == {marker[0]} and len(stripped) >= len(marker):
                marker = ""
        elif fence:
            marker = fence.group(1)
        else:
            lines.append(line)
    return lines


def _slug(heading: str) -> str:
    """The anchor GitHub gives ``heading``."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)
    text = "".join(char for char in text.lower() if char.isalnum() or char in " -_")
    return text.replace(" ", "-")


def _anchors(path: Path) -> set[str]:
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    for line in _prose(path.read_text(encoding="utf-8")):
        heading = _HEADING.fullmatch(line)
        if not heading:
            continue
        slug = _slug(heading.group(2))
        seen = counts.get(slug, 0)
        anchors.add(slug if seen == 0 else f"{slug}-{seen}")
        counts[slug] = seen + 1
    return anchors


def test_every_link_in_the_user_documents_resolves() -> None:
    broken: list[str] = []
    for name in USER_DOCUMENTS:
        source = REPO_ROOT / name
        for number, line in enumerate(_prose(source.read_text(encoding="utf-8")), start=1):
            for target in _LINK.findall(re.sub(r"`[^`]*`", "", line)):
                if target.startswith(BLOB):
                    path_part, _, anchor = target[len(BLOB) :].partition("#")
                    resolved = REPO_ROOT / path_part
                elif re.match(r"[a-z][a-z0-9+.-]*:", target):
                    continue  # another site or a mailto: link
                else:
                    path_part, _, anchor = target.partition("#")
                    resolved = (source.parent / path_part) if path_part else source
                if not resolved.exists():
                    broken.append(f"{name} (prose line {number}): {target}: no such file")
                elif anchor and resolved.suffix == ".md" and anchor not in _anchors(resolved):
                    broken.append(f"{name} (prose line {number}): {target}: no such heading")
    assert broken == []
