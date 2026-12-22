"""Incremental runs: ``--changed-only`` and ``--base`` (ADR 0025).

Every test builds a real git repository in a temporary directory and runs the real git
binary; nothing about git is faked.  The audits that follow are real too: SMT-LIB2 specs
(Z3 only) keep the ``audit`` tests fast, and ``audit-tests`` runs pytest for its mutants.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest
from typer.testing import CliRunner

from custodes.api import audit_paths, audit_tests
from custodes.changes import ChangedFiles, changed_files
from custodes.cli import app
from custodes.errors import ChangeSetError

REPO_ROOT = Path(__file__).resolve().parents[1]
SPEC = (REPO_ROOT / "examples" / "withdraw.smt2").read_text(encoding="utf-8")

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs the git binary")


def git(root: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", *arguments],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
    )
    return completed.stdout


def write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text), encoding="utf-8")


def commit(root: Path, message: str) -> None:
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", message)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repository on branch ``main`` with one commit, outside any other repository."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.invalid")
    write(
        root,
        {
            "a.py": "A = 1\n",
            "b.py": "B = 1\n",
            "sub/c.py": "C = 1\n",
            ".gitignore": "ignored.py\n",
        },
    )
    commit(root, "first")
    return root


def names(changes: ChangedFiles) -> set[str]:
    return {path.relative_to(changes.root).as_posix() for path in changes.files}


# ---------------------------------------------------------------------------
# Which files changed
# ---------------------------------------------------------------------------


def test_changed_only_lists_unstaged_staged_and_untracked_files_but_not_ignored_ones(
    repo: Path,
) -> None:
    write(repo, {"a.py": "A = 2\n", "new staged.py": "N = 1\n", "untracked é.py": "U = 1\n"})
    git(repo, "add", "new staged.py")
    write(repo, {"ignored.py": "I = 1\n"})
    changes = changed_files(cwd=repo)
    assert names(changes) == {"a.py", "new staged.py", "untracked é.py"}
    assert changes.base == "HEAD"
    assert changes.merge_base == git(repo, "rev-parse", "HEAD").strip()
    assert changes.root == repo.resolve()
    assert changes.deleted == 0


def test_a_clean_work_tree_has_no_changed_files(repo: Path) -> None:
    assert changed_files(cwd=repo).files == frozenset()


def test_deleted_files_are_counted_and_renamed_files_count_under_their_new_name(
    repo: Path,
) -> None:
    git(repo, "rm", "-q", "b.py")
    git(repo, "mv", "sub/c.py", "sub/renamed.py")
    changes = changed_files(cwd=repo)
    assert names(changes) == {"sub/renamed.py"}
    assert changes.deleted == 1
    assert not changes.contains(repo / "sub" / "c.py")
    assert changes.contains(repo / "sub" / "renamed.py")


def test_base_compares_with_the_merge_base_and_ignores_what_the_base_gained_since(
    repo: Path,
) -> None:
    git(repo, "switch", "-q", "-c", "feature")
    write(repo, {"a.py": "A = 2\n"})
    commit(repo, "feature work")
    git(repo, "switch", "-q", "main")
    write(repo, {"b.py": "B = 2\n"})
    commit(repo, "main moves on")
    git(repo, "switch", "-q", "feature")
    write(repo, {"sub/c.py": "C = 2\n"})  # not committed yet: still part of the change
    changes = changed_files("main", cwd=repo)
    assert names(changes) == {"a.py", "sub/c.py"}
    assert changes.base == "main"
    assert changes.merge_base == git(repo, "merge-base", "main", "feature").strip()


def test_paths_are_found_from_a_subdirectory_and_compared_resolved(repo: Path) -> None:
    write(repo, {"sub/c.py": "C = 2\n"})
    changes = changed_files(cwd=repo / "sub")
    assert names(changes) == {"sub/c.py"}
    assert changes.contains(repo / "sub" / ".." / "sub" / "c.py")
    assert not changes.contains(repo / "a.py")


@pytest.mark.parametrize(
    ("ref", "message"),
    [
        ("no-such-branch", "git ref `no-such-branch` does not exist or is not a commit"),
        ("--output=x", "`--output=x` is not a git ref"),
        ("", "`` is not a git ref"),
    ],
)
def test_a_bad_ref_is_a_clean_error(repo: Path, ref: str, message: str) -> None:
    with pytest.raises(ChangeSetError) as raised:
        changed_files(ref, cwd=repo)
    assert str(raised.value).startswith(message)


def test_outside_a_work_tree_is_a_clean_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    with pytest.raises(ChangeSetError, match="not inside a git work tree"):
        changed_files(cwd=tmp_path)


def test_a_repository_without_commits_is_a_clean_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    git(tmp_path, "init", "-q")
    with pytest.raises(ChangeSetError, match="has no commits yet"):
        changed_files(cwd=tmp_path)


def test_unrelated_histories_are_a_clean_error(repo: Path) -> None:
    git(repo, "switch", "-q", "--orphan", "other")
    write(repo, {"o.py": "O = 1\n"})
    commit(repo, "unrelated")
    with pytest.raises(ChangeSetError, match="`main` and HEAD have no common ancestor"):
        changed_files("main", cwd=repo)


def test_a_missing_git_binary_is_a_clean_error(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(repo / "no-such-directory"))
    with pytest.raises(ChangeSetError, match="git is not installed or not on PATH"):
        changed_files(cwd=repo)


# ---------------------------------------------------------------------------
# custodes audit
# ---------------------------------------------------------------------------


@pytest.fixture
def specs(repo: Path) -> Path:
    write(repo, {"specs/one.smt2": SPEC, "specs/two.smt2": SPEC, "specs/three.smt2": SPEC})
    commit(repo, "specs")
    return repo


def test_audit_audits_only_the_changed_files_and_counts_the_others(specs: Path) -> None:
    write(specs, {"specs/two.smt2": SPEC + "; changed\n"})
    changes = changed_files(cwd=specs)
    report = audit_paths([specs / "specs"], changed=changes)
    assert report.files == [str(specs / "specs" / "two.smt2")]
    assert report.changes is not None
    assert report.changes.audited == [str(specs / "specs" / "two.smt2")]
    assert report.changes.skipped == 2
    assert not report.changes.no_targets
    assert report.passed


def test_a_file_named_on_the_command_line_that_did_not_change_is_skipped(specs: Path) -> None:
    write(specs, {"specs/two.smt2": SPEC + "; changed\n"})
    report = audit_paths(
        [specs / "specs" / "one.smt2", specs / "specs" / "two.smt2"],
        changed=changed_files(cwd=specs),
    )
    assert report.files == [str(specs / "specs" / "two.smt2")]
    assert report.changes is not None
    assert report.changes.skipped == 1


def test_a_missing_path_is_still_an_error_in_an_incremental_run(specs: Path) -> None:
    report = audit_paths([specs / "specs" / "gone.smt2"], changed=changed_files(cwd=specs))
    assert not report.passed
    assert "no such file or directory" in report.errors[0].message


def invoke(cwd: Path, *arguments: str) -> tuple[int, str, str]:
    previous = Path.cwd()
    os.chdir(cwd)
    try:
        result = CliRunner().invoke(app, list(arguments), catch_exceptions=False)
    finally:
        os.chdir(previous)
    return result.exit_code, result.stdout, result.stderr


def test_no_changed_file_is_reported_as_no_targets_not_as_a_silent_pass(specs: Path) -> None:
    code, out, _ = invoke(specs, "audit", "specs", "--changed-only")
    assert code == 0
    assert "0 changed files audited, 3 unchanged skipped (compared with HEAD" in out
    assert "Verdict: NO_TARGETS" in out
    assert "PASSED" not in out
    code, out, _ = invoke(specs, "audit", "specs", "--changed-only", "-o", "report.json")
    assert code == 0
    assert "audit: NO_TARGETS;" in out or ": NO_TARGETS;" in out
    data = json.loads((specs / "report.json").read_text(encoding="utf-8"))
    assert data["changes"]["no_targets"] is True
    assert data["changes"]["audited"] == []
    assert data["changes"]["skipped"] == 3


def test_the_command_line_compares_with_a_base_branch(specs: Path) -> None:
    git(specs, "switch", "-q", "-c", "feature")
    write(specs, {"specs/three.smt2": SPEC + "; feature\n"})
    commit(specs, "feature")
    code, out, _ = invoke(specs, "audit", "specs", "--base", "main", "--format", "json")
    assert code == 0, out
    data = json.loads(out)
    assert data["files"] == [os.path.join("specs", "three.smt2")]
    assert data["changes"]["base"] == "main"
    assert data["changes"]["merge_base"] == git(specs, "rev-parse", "main").strip()
    assert data["passed"] is True


def test_changed_only_and_base_together_or_a_bad_ref_are_usage_errors(specs: Path) -> None:
    code, _, err = invoke(specs, "audit", "specs", "--changed-only", "--base", "main")
    assert code == 2
    assert "--changed-only and --base cannot be used together" in " ".join(err.split())
    code, _, err = invoke(specs, "audit", "specs", "--base", "nope")
    assert code == 2
    assert "git ref `nope` does not exist" in " ".join(err.split())


# ---------------------------------------------------------------------------
# custodes audit-tests
# ---------------------------------------------------------------------------


@pytest.fixture
def project(repo: Path) -> Path:
    write(
        repo,
        {
            "pyproject.toml": "[tool.pytest.ini_options]\npythonpath = ['src']\n",
            "src/calc.py": "def double(x: int) -> int:\n    return x * 2\n",
            "src/other.py": "def triple(x: int) -> int:\n    return x * 3\n",
            "tests/test_calc.py": """\
                from calc import double

                def test_double():
                    assert double(3) == 6
                """,
            "tests/test_other.py": """\
                from other import triple

                def test_triple():
                    triple(3)
                """,
        },
    )
    commit(repo, "project")
    return repo


def test_audit_tests_checks_only_the_changed_test_files(project: Path) -> None:
    write(
        project,
        {"tests/test_calc.py": "from calc import double\n\ndef test_double():\n    double(3)\n"},
    )
    report = audit_tests(
        [project / "tests"], changed=changed_files(cwd=project), project_root=project
    )
    assert [t.test_id for t in report.tests] == ["tests/test_calc.py::test_double"]
    assert {f.kind.value for f in report.findings} == {"NO_ASSERTIONS"}
    assert report.changes is not None
    assert report.changes.audited == [str(project / "tests" / "test_calc.py")]
    assert report.changes.skipped == 1  # tests/test_other.py: its missing assertion is old


def test_audit_tests_mutates_only_the_changed_target_files(project: Path) -> None:
    write(project, {"src/calc.py": "def double(x: int) -> int:\n    return x + x\n"})
    report = audit_tests(
        [project / "tests"],
        target=project / "src",
        changed=changed_files(cwd=project),
        project_root=project,
    )
    assert [f.function for f in report.mutation.functions] == ["calc.double"]
    assert report.mutation.unmapped == []
    assert report.findings == []  # no test file changed
    assert report.changes is not None
    assert report.changes.audited == [str(project / "src" / "calc.py")]
    assert report.changes.skipped == 3  # two test files and src/other.py
    assert report.passed, report.failure_reasons


def test_audit_tests_without_changes_is_no_targets(project: Path) -> None:
    code, out, _ = invoke(project, "audit-tests", "tests", "--target", "src", "--changed-only")
    assert code == 0, out
    assert "0 changed files audited, 4 unchanged skipped" in out
    assert "Verdict: NO_TARGETS" in out
