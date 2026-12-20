"""Recovery of the sandbox from workers that die or stall (:mod:`custodes.runtime.sandbox`).

Regression tests for F1/F2 of the adversarial review: a worker that dies, stalls
or runs out of wall-clock time must not turn the inputs it never ran, or ran
successfully, into failures.  Real worker processes, nothing mocked.  Kept apart
from ``test_sandbox.py`` because each stall costs the watchdog's full allowance.
"""

from __future__ import annotations

import contextlib
import os
import signal
import textwrap
import time
from pathlib import Path

from pydantic import JsonValue

from custodes.config import AuditConfig
from custodes.runtime import ExecOutcome, ExecutionJob, SubprocessExecutor
from custodes.runtime.base import NOT_RUN_PREFIX, is_not_run
from custodes.runtime.sandbox import MAX_WORKER_DEATHS_PER_JOB, module_load_timeout

CONFIG = AuditConfig(exec_timeout_s=0.5, exec_total_timeout_s=60.0)


def make_job(source: str, function: str, inputs: list[dict[str, JsonValue]]) -> ExecutionJob:
    return ExecutionJob(
        module_source=textwrap.dedent(source), function_name=function, inputs=inputs
    )


def ok_values(outcomes: list[ExecOutcome]) -> list[JsonValue]:
    assert all(o.status == "ok" for o in outcomes), outcomes
    return [o.value for o in outcomes]


def errors(outcomes: list[ExecOutcome]) -> list[str | None]:
    assert all(o.status == "error" for o in outcomes), outcomes
    return [o.error for o in outcomes]


def test_module_code_that_cannot_be_interrupted_is_an_import_failure() -> None:
    stuck, after = SubprocessExecutor(CONFIG).run(
        [
            make_job("X = sum(range(10 ** 13))\ndef f(x): return x", "f", [{"x": 1}, {"x": 2}]),
            make_job("def g(x):\n    return x + 1", "g", [{"x": 1}]),
        ]
    )
    limit = module_load_timeout(CONFIG)
    message = (
        f"import failed: module code did not finish within {limit:g} s and could not be "
        "interrupted (the worker stalled)"
    )
    assert errors(stuck) == [message, message]
    assert ok_values(after) == [2]


def test_a_job_whose_worker_keeps_dying_stops_after_a_few_attempts(tmp_path: Path) -> None:
    marker = tmp_path / "loads.txt"
    source = f"""
    import os
    with open({str(marker)!r}, "a") as handle:
        handle.write("load\\n")

    def f(x: int) -> int:
        os._exit(7)
    """
    [outcomes] = SubprocessExecutor(CONFIG).run(
        [make_job(source, "f", [{"x": v} for v in range(10)])]
    )
    crashes = [o for o in outcomes if o.error == "worker crashed: exit code 7"]
    skipped = [o for o in outcomes if is_not_run(o)]
    assert len(crashes) == MAX_WORKER_DEATHS_PER_JOB
    assert outcomes[:MAX_WORKER_DEATHS_PER_JOB] == crashes
    assert len(skipped) == 10 - MAX_WORKER_DEATHS_PER_JOB
    assert all(o.status == "error" for o in skipped)
    assert all(
        o.error == f"{NOT_RUN_PREFIX}the worker died {MAX_WORKER_DEATHS_PER_JOB} times on "
        "earlier inputs of this job"
        for o in skipped
    )
    assert marker.read_text().count("load") == MAX_WORKER_DEATHS_PER_JOB


def _gone(pid: int) -> bool:
    """The process no longer exists (or is a zombie waiting to be reaped)."""
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as handle:
            return handle.read().rpartition(")")[2].split()[0] == "Z"
    except OSError:
        return True


def test_processes_that_leave_the_workers_session_are_ended_too(tmp_path: Path) -> None:
    """F9: a helper started with `start_new_session=True` is outside the worker's
    process group, so killing the group left it running after `run()` returned."""
    if not Path("/proc/self/environ").exists():  # pragma: no cover - non-Linux
        return
    marker = tmp_path / "pids.txt"
    source = f"""
    import subprocess

    def f(x: int) -> int:
        helper = subprocess.Popen(["sleep", "120"], start_new_session=True)
        with open({str(marker)!r}, "a") as handle:
            handle.write(f"{{helper.pid}} ")
        return x
    """
    [outcomes] = SubprocessExecutor(CONFIG).run([make_job(source, "f", [{"x": 1}, {"x": 2}])])
    assert ok_values(outcomes) == [1, 2]
    pids = [int(line) for line in marker.read_text().split()]
    assert len(pids) == 2
    try:
        deadline = time.monotonic() + 10
        while not all(_gone(pid) for pid in pids) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert all(_gone(pid) for pid in pids)
    finally:
        for pid in pids:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
