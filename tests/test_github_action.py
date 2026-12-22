"""The reusable GitHub Action (``action.yml``, ADR 0018).

The action's install step needs uv and the network, so it runs only on GitHub (the
``action`` job of ``.github/workflows/ci.yml``).  Its audit step is plain bash; here it
runs for real against this repository's examples, with the ``custodes`` command of the
test environment, the way the runner calls it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
ACTION = REPO_ROOT / "action.yml"
SHA_PIN = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")


def _action() -> dict[str, Any]:
    data = yaml.safe_load(ACTION.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _step(step_id: str) -> dict[str, Any]:
    steps: list[dict[str, Any]] = _action()["runs"]["steps"]
    (step,) = [step for step in steps if step.get("id") == step_id]
    return step


def _custodes_command() -> str:
    found = shutil.which("custodes", path=str(Path(sys.executable).parent))
    assert found, "the custodes console script is not installed next to the interpreter"
    return found


def _run_audit_step(
    tmp_path: Path, cwd: Path = REPO_ROOT, **inputs: str
) -> tuple[int, dict[str, str], Path]:
    """Run the audit step's script as the runner does; returns (exit, outputs, sarif).

    Inputs are given with ``_`` for ``-`` (``base_ref="HEAD"``); the audit-tests report is
    written next to the audit report, as ``custodes-tests.sarif``, and the step's output to
    ``step.log``.
    """
    action = _action()
    values = {name: str(spec.get("default", "")) for name, spec in action["inputs"].items()}
    values |= {name.replace("_", "-"): value for name, value in inputs.items()}
    sarif = tmp_path / values["sarif-file"]
    values["sarif-file"] = str(sarif)
    values["tests-sarif-file"] = str(tmp_path / values["tests-sarif-file"])
    step = _step("audit")
    env = dict(os.environ)
    for name, expression in step["env"].items():
        match = re.fullmatch(
            r"\$\{\{ (inputs\.([\w-]+)|steps\.install\.outputs\.executable) \}\}", expression
        )
        assert match, expression
        env[name] = values[match.group(2)] if match.group(2) else _custodes_command()
    output = tmp_path / "github_output"
    output.write_text("", encoding="utf-8")
    env["GITHUB_OUTPUT"] = str(output)
    completed = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    (tmp_path / "step.log").write_text(completed.stdout + completed.stderr, encoding="utf-8")
    outputs = dict(
        line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines() if line
    )
    return completed.returncode, outputs, sarif


def test_the_action_is_a_composite_action_with_documented_inputs() -> None:
    action = _action()
    assert action["runs"]["using"] == "composite"
    assert set(action["inputs"]) == {
        "mode",
        "paths",
        "tests",
        "target",
        "base-ref",
        "min-mks",
        "args",
        "tests-args",
        "sarif-file",
        "tests-sarif-file",
        "upload-sarif",
        "category",
        "python-version",
        "version",
    }
    # Backward compatible (ADR 0025): the inputs of earlier versions mean what they meant,
    # and every new input defaults to the old behaviour (audit `paths`, every file).
    assert action["inputs"]["mode"]["default"] == "audit"
    assert action["inputs"]["base-ref"]["default"] == ""
    assert action["inputs"]["min-mks"]["default"] == ""
    assert not any(
        "${{" in spec["description"] for spec in action["inputs"].values()
    )  # GitHub would read it as an expression
    assert all(spec.get("description") for spec in action["inputs"].values())
    assert set(action["outputs"]) == {
        "exit-code",
        "audit-exit-code",
        "tests-exit-code",
        "sarif-file",
        "tests-sarif-file",
    }
    assert action["outputs"]["exit-code"]["value"] == "${{ steps.audit.outputs.exit_code }}"


def test_the_action_pins_every_action_it_uses_to_a_commit() -> None:
    for step in _action()["runs"]["steps"]:
        if "uses" in step:
            assert SHA_PIN.match(step["uses"]), step["uses"]


def test_no_input_is_interpolated_into_a_script() -> None:
    """Inputs reach the scripts through `env` only, so they cannot inject shell code."""
    for step in _action()["runs"]["steps"]:
        if "run" in step:
            assert "${{" not in step["run"], step["name"]
            assert step["shell"] == "bash"


def test_the_uploads_run_only_when_asked_and_a_report_was_written() -> None:
    steps: list[dict[str, Any]] = _action()["runs"]["steps"]
    upload, tests_upload = [s for s in steps if "upload-sarif" in str(s.get("uses", ""))]
    assert upload["if"] == (
        "inputs.upload-sarif == 'true' && steps.audit.outputs.sarif_written == 'true'"
    )
    assert upload["with"] == {
        "sarif_file": "${{ inputs.sarif-file }}",
        "category": "${{ inputs.category }}",
    }
    assert tests_upload["if"] == (
        "inputs.upload-sarif == 'true' && steps.audit.outputs.tests_sarif_written == 'true'"
    )
    assert tests_upload["with"] == {
        "sarif_file": "${{ inputs.tests-sarif-file }}",
        "category": "${{ inputs.category }}-tests",
    }
    assert _action()["inputs"]["category"]["default"] == "custodes"
    assert steps[-1]["env"] == {"EXIT_CODE": "${{ steps.audit.outputs.exit_code }}"}


def test_the_action_leaves_the_callers_path_and_problem_matchers_alone() -> None:
    """setup-uv must not put its uv first on the caller's PATH (ADR 0018 section 4)."""
    setup = _step("uv")
    assert setup["uses"].startswith("astral-sh/setup-uv@")
    assert setup["env"] == {"UV_NO_MODIFY_PATH": "1"}
    assert setup["with"] == {"enable-cache": False, "add-problem-matchers": False}
    install = _step("install")
    assert install["env"]["SETUP_UV_PATH"] == "${{ steps.uv.outputs.uv-path }}"
    assert re.findall(r"\buv tool\b", install["run"]) == []  # never the uv on PATH
    assert install["run"].count('"$SETUP_UV_PATH" tool') == 2


def test_the_audit_step_passes_on_specs_that_pass_the_gate(tmp_path: Path) -> None:
    status, outputs, sarif = _run_audit_step(
        tmp_path, paths="examples/withdraw.py\nexamples/withdraw.smt2"
    )
    assert status == 0
    assert outputs == {"exit_code": "0", "audit_exit_code": "0", "sarif_written": "true"}
    assert '"ruleId": "REDUNDANT_CLAUSE"' in sarif.read_text(encoding="utf-8")


def test_the_audit_step_records_a_failed_gate_without_failing_itself(tmp_path: Path) -> None:
    """The step itself succeeds, so the report can be uploaded; the last step fails."""
    status, outputs, sarif = _run_audit_step(tmp_path, paths="examples/weak_withdraw.py")
    assert status == 0
    assert outputs == {"exit_code": "1", "audit_exit_code": "1", "sarif_written": "true"}
    assert '"ruleId": "WEAK_SPEC"' in sarif.read_text(encoding="utf-8")


def test_the_audit_step_passes_extra_arguments_to_custodes(tmp_path: Path) -> None:
    status, outputs, _ = _run_audit_step(
        tmp_path, paths="examples/weak_withdraw.py", args="--min-mks 0.1"
    )
    assert status == 0
    assert outputs["exit_code"] == "0"  # MKS 0.12 meets a threshold of 0.1


@pytest.mark.parametrize("paths", ["", "  \n "])
def test_the_audit_step_rejects_empty_paths(tmp_path: Path, paths: str) -> None:
    status, outputs, sarif = _run_audit_step(tmp_path, paths=paths)
    assert status == 2
    assert outputs == {}
    assert not sarif.exists()


def test_a_missing_path_is_reported_with_exit_code_2(tmp_path: Path) -> None:
    status, outputs, _ = _run_audit_step(tmp_path, paths="examples/no_such_file.py")
    assert status == 0
    assert outputs == {"exit_code": "2", "audit_exit_code": "2", "sarif_written": "true"}


def test_min_mks_is_passed_to_custodes(tmp_path: Path) -> None:
    status, outputs, _ = _run_audit_step(tmp_path, paths="examples/weak_withdraw.py", min_mks="0.1")
    assert status == 0
    assert outputs["exit_code"] == "0"  # MKS 0.12 meets a threshold of 0.1


def test_mode_audit_tests_audits_the_test_suite_only(tmp_path: Path) -> None:
    status, outputs, _ = _run_audit_step(
        tmp_path, mode="audit-tests", tests="tests/fixtures/audit_tests/tests"
    )
    assert status == 0
    assert outputs == {"exit_code": "1", "tests_exit_code": "1", "tests_sarif_written": "true"}
    report = (tmp_path / "custodes-tests.sarif").read_text(encoding="utf-8")
    assert '"ruleId": "NO_ASSERTIONS"' in report
    assert not (tmp_path / "custodes.sarif").exists()


def test_mode_both_reports_the_larger_exit_code(tmp_path: Path) -> None:
    status, outputs, _ = _run_audit_step(
        tmp_path,
        mode="both",
        paths="examples/withdraw.smt2",
        tests="tests/fixtures/audit_tests/tests",
    )
    assert status == 0
    assert outputs == {
        "audit_exit_code": "0",
        "sarif_written": "true",
        "tests_exit_code": "1",
        "tests_sarif_written": "true",
        "exit_code": "1",
    }


@pytest.mark.parametrize(
    ("inputs", "message"),
    [
        ({"mode": "lint"}, "the 'mode' input must be audit, audit-tests or both, not 'lint'"),
        ({"mode": "audit-tests", "tests": " "}, "the 'tests' input names no file or directory"),
    ],
)
def test_a_bad_mode_or_empty_tests_is_rejected(
    tmp_path: Path, inputs: dict[str, str], message: str
) -> None:
    status, outputs, _ = _run_audit_step(tmp_path, paths="examples/withdraw.smt2", **inputs)
    assert status == 2
    assert outputs == {}
    assert f"::error::{message}" in (tmp_path / "step.log").read_text(encoding="utf-8")


@pytest.mark.skipif(shutil.which("git") is None, reason="needs the git binary")
def test_base_ref_audits_only_the_changed_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    repo = tmp_path / "repo"
    (repo / "specs").mkdir(parents=True)
    spec = (REPO_ROOT / "examples" / "withdraw.smt2").read_text(encoding="utf-8")
    for name in ("old.smt2", "new.smt2"):
        (repo / "specs" / name).write_text(spec, encoding="utf-8")
    for command in (
        ["init", "-q", "-b", "main"],
        ["-c", "user.name=T", "-c", "user.email=t@example.invalid", "add", "-A"],
        ["-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "1"],
    ):
        subprocess.run(["git", *command], cwd=repo, check=True, capture_output=True)
    (repo / "specs" / "new.smt2").write_text(spec + "; changed\n", encoding="utf-8")
    status, outputs, sarif = _run_audit_step(tmp_path, cwd=repo, paths="specs", base_ref="HEAD")
    assert status == 0
    assert outputs["exit_code"] == "0"
    changes = json.loads(sarif.read_text(encoding="utf-8"))["runs"][0]["properties"]["custodes"][
        "changes"
    ]
    assert changes["audited"] == [os.path.join("specs", "new.smt2")]
    assert changes["skipped"] == 1
