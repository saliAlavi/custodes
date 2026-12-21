"""Run a user's pytest suite in a separate process (:class:`SuiteRunner` adapter, ADR 0022 §6).

:class:`PytestRunner` runs each :class:`~custodes.runtime.base.SuiteRunJob` as
``PYTHON custodes_pytest_bootstrap.py RUN.json`` (:mod:`custodes.runtime.pytest_bootstrap`,
copied into a private temporary directory) in the job's working directory:

* in a new session (its own process group), killed with the whole group after the job's
  time limit, and -- on Linux, best effort -- with every process of the user whose
  environment carries the run's random token (children that left the group);
* with the parent's environment plus ``PYTHONHASHSEED=0``, ``PYTHONDONTWRITEBYTECODE=1``, a
  private, empty Hypothesis storage directory (no example database is shared between runs)
  and a private ``TMPDIR`` (also ``TEMP``/``TMP``), with ``--hypothesis-seed`` set and
  pytest's ``--basetemp`` inside the run's directory (the user's own pytest temporary
  directories are never rotated away);
* with report and log files that the project's pytest options name (``--junitxml``,
  ``log_file``, ...) written into the run's directory, not the project;
* with a private, empty pytest cache directory (``--lf``, ``--ff``, ``--sw`` see no other
  run, and nothing is written to the project's ``.pytest_cache``);
* with ``RLIMIT_AS``/``RLIMIT_CPU`` limits where the platform has them (the CPU limit allows
  every core for the whole time limit: it only backs up the wall-clock kill);
* holding the write end of a pipe whose read end the run watches: if this process ends in
  any way (even ``SIGKILL``), the run kills its own process group.

A run whose collection failed is an ``error`` whatever pytest's exit status (with
``--continue-on-collection-errors`` pytest exits with 1, as for a failed test).  A run in
which pytest-timeout (a project's ``timeout`` setting) stopped a test is a ``timeout``, as
when the run's own time limit ends it.

Up to ``jobs`` runs go at the same time; outcomes come back in job order and do not depend
on the order the runs finish in.  The runs share the project directory as their working
directory, so tests that write files there (not in ``tmp_path``) can disturb each other when
``jobs`` is more than 1.  ``KeyboardInterrupt`` (Ctrl-C) or a cancelled surrounding call stops
every run at once: the running ones are killed and the queued ones never start.
"""

from __future__ import annotations

import json
import math
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import nullcontext, suppress
from pathlib import Path
from typing import Any

from custodes.cancellation import CancellationToken, current_token
from custodes.errors import ExecutionError
from custodes.runtime.base import SuiteRunJob, SuiteRunOutcome, SuiteStatus
from custodes.runtime.processes import kill_marked_processes, signal_name, wait_for_exit

__all__ = ["BOOTSTRAP_NAME", "RUN_TOKEN_ENV", "PytestRunner"]

BOOTSTRAP_NAME = "custodes_pytest_bootstrap.py"
"""File name of the bootstrap script in the runner's temporary directory."""

RUN_TOKEN_ENV = "CUSTODES_TEST_RUN_TOKEN"
"""Environment variable with each run's random token (to find processes that left the group)."""

_WAIT_SLICE_S = 0.2
"""Longest time the calling thread waits for the runs without checking for a signal."""

_CPU_EXTRA_S = 30
"""CPU seconds per core beyond a run's wall-clock limit (the wall clock ends it first)."""

_DETAIL_CHARS = 1500
"""How much of the end of a run's output an ``error`` outcome quotes."""

_EXIT_STATUSES: dict[int, SuiteStatus] = {0: "passed", 1: "failed", 5: "no_tests"}
"""pytest exit statuses with their own outcome; every other status is ``error``."""

_PYTEST_STATUS_NAMES = {2: "interrupted", 3: "internal error", 4: "usage error"}


class PytestRunner:
    """Runs pytest in a fresh interpreter per job.

    Args:
        python: The interpreter that runs the tests (default: the one running Custodes).
            It needs pytest and the project's dependencies, not Custodes.
        jobs: How many runs may go at the same time (at least 1).
        memory_mb: Address-space limit of a run (``None``: no limit).
        hypothesis_seed: Seed passed to Hypothesis' pytest plugin (``--hypothesis-seed``).
    """

    def __init__(
        self,
        *,
        python: str | None = None,
        jobs: int = 1,
        memory_mb: int | None = 4096,
        hypothesis_seed: int = 0,
    ) -> None:
        """Configure the runner (see the class docstring)."""
        if jobs < 1:
            raise ValueError(f"jobs must be at least 1, got {jobs}")
        self.python = _interpreter(python or sys.executable)
        self.jobs = jobs
        self.memory_mb = memory_mb
        self.hypothesis_seed = hypothesis_seed

    def run(self, jobs: Sequence[SuiteRunJob]) -> list[SuiteRunOutcome]:
        """Run every job (up to :attr:`jobs` at a time); one outcome per job, in job order.

        Raises:
            ExecutionError: if the interpreter cannot be started.
            custodes.errors.OperationCancelled: if the surrounding call was cancelled.
        """
        if not jobs:
            return []
        if not self.python:
            raise ExecutionError("cannot run the tests: no Python interpreter is known")
        # The batch's own token: Ctrl-C in this thread, or the surrounding call's
        # cancellation, cancels it, which kills the running processes and keeps the queued
        # jobs from starting.
        batch = CancellationToken()
        outer = current_token()
        with (
            tempfile.TemporaryDirectory(prefix="custodes-tests-") as directory,
            outer.interrupter(batch.cancel) if outer is not None else nullcontext(),
        ):
            bootstrap = Path(directory) / BOOTSTRAP_NAME
            shutil.copyfile(Path(__file__).with_name("pytest_bootstrap.py"), bootstrap)
            workers = min(self.jobs, len(jobs))
            pool = ThreadPoolExecutor(max_workers=workers)
            futures = []
            try:
                futures = [
                    pool.submit(self._run_one, Path(directory), index, job, batch)
                    for index, job in enumerate(jobs)
                ]
                pending = set(futures)
                while pending:
                    # In slices: a signal (Ctrl-C) that the kernel hands to a worker thread
                    # runs its handler only when this thread next runs Python code.
                    _, pending = wait(pending, timeout=_WAIT_SLICE_S)
                return [future.result() for future in futures]
            except BaseException:
                batch.cancel()
                for future in futures:
                    future.cancel()
                raise
            finally:
                pool.shutdown(wait=True, cancel_futures=True)

    def _run_one(
        self,
        directory: Path,
        index: int,
        job: SuiteRunJob,
        cancellation: CancellationToken,
    ) -> SuiteRunOutcome:
        cancellation.raise_if_cancelled()
        run_directory = directory / f"run-{index:05d}"
        storage = run_directory / "hypothesis"
        temporary = run_directory / "tmp"
        outputs = run_directory / "outputs"
        for private in (storage, temporary, outputs):
            private.mkdir(parents=True)
        result_path = run_directory / "result.json"
        # The run watches the read end; only this process holds the write end, so the run
        # sees end of file when this process is gone, however it ended.
        watch_fd, held_fd = os.pipe()
        try:
            config = {
                "test_files": list(job.test_files),
                "served": [module.model_dump() for module in job.served],
                "result": str(result_path),
                "basetemp": str(run_directory / "basetemp"),
                "output_dir": str(outputs),
                "cache_dir": str(run_directory / "cache"),
                "memory_mb": self.memory_mb,
                "cpu_s": (math.ceil(job.timeout_s) + _CPU_EXTRA_S) * max(1, os.cpu_count() or 1),
                "hypothesis_seed": self.hypothesis_seed,
                "watch_fd": watch_fd,
            }
            config_path = run_directory / "run.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")
            token = secrets.token_hex(16)
            env = dict(os.environ)
            env.update(
                PYTHONHASHSEED="0",
                PYTHONDONTWRITEBYTECODE="1",
                HYPOTHESIS_STORAGE_DIRECTORY=str(storage),
                TMPDIR=str(temporary),
                TEMP=str(temporary),
                TMP=str(temporary),
            )
            env[RUN_TOKEN_ENV] = token
            command = [self.python, str(directory / BOOTSTRAP_NAME), str(config_path)]
            output_path = run_directory / "output.log"
            started = time.monotonic()
            with open(output_path, "wb") as output:
                try:
                    process = subprocess.Popen(
                        command,
                        stdin=subprocess.DEVNULL,
                        stdout=output,
                        stderr=subprocess.STDOUT,
                        cwd=job.cwd,
                        env=env,
                        close_fds=True,
                        pass_fds=(watch_fd,),
                        start_new_session=True,
                    )
                except (OSError, ValueError) as exc:
                    raise ExecutionError(f"cannot start the test run {command}: {exc}") from exc
                try:
                    with cancellation.interrupter(process.kill):
                        exited = wait_for_exit(process, job.timeout_s)
                finally:
                    with suppress(ProcessLookupError, PermissionError):
                        os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                    kill_marked_processes(f"{RUN_TOKEN_ENV}={token}".encode("ascii"))
        finally:
            os.close(watch_fd)
            os.close(held_fd)
        duration = time.monotonic() - started
        cancellation.raise_if_cancelled()
        if not exited:
            # The limit itself is not quoted: it comes from a measured duration, and the same
            # input must give the same report.
            return SuiteRunOutcome(
                status="timeout",
                detail="the tests did not finish within the time limit",
                duration_s=duration,
            )
        return _outcome(process.returncode, result_path, output_path, duration)


def _outcome(
    returncode: int, result_path: Path, output_path: Path, duration: float
) -> SuiteRunOutcome:
    """The outcome of a run that exited, from its result file (or its output if it has none)."""
    result = _read_result(result_path)
    if result is None or result.get("exit_code") != returncode:
        if returncode < 0:
            why = (
                f"the test process was killed by signal {-returncode} ({signal_name(-returncode)})"
            )
        elif result is not None and result.get("error"):
            why = str(result["error"])
        else:
            why = f"the test process ended with exit status {returncode} before pytest finished"
        return SuiteRunOutcome(
            status="error",
            exit_code=returncode,
            detail=f"{why}; output ends with: {_tail(output_path)}",
            duration_s=duration,
        )
    status = _EXIT_STATUSES.get(returncode, "error")
    errors = [str(e) for e in result.get("collection_errors", [])]
    timed_out = [str(node) for node in result.get("timed_out", [])]
    detail = None
    if timed_out and status != "error":
        status = "timeout"
        detail = f"the project's pytest-timeout limit stopped `{timed_out[0]}`"
    elif errors and status != "error":
        # ``--continue-on-collection-errors``: pytest went on (exit status 1 or 0), but a
        # file it could not collect is no evidence about any test.
        status = "error"
        detail = f"pytest could not collect the tests: {errors[0]}"[: _DETAIL_CHARS + 100]
    elif status == "error":
        name = _PYTEST_STATUS_NAMES.get(returncode, f"exit status {returncode}")
        shown = errors[0] if errors else _tail(output_path)
        detail = f"pytest ended with {name}: {shown}"[: _DETAIL_CHARS + 100]
    return SuiteRunOutcome(
        status=status,
        exit_code=returncode,
        failed=[str(node) for node in result.get("failed", [])],
        passed=int(result.get("passed", 0)),
        skipped=int(result.get("skipped", 0)),
        imported=[str(name) for name in result.get("imported", [])],
        unserved={str(k): str(v) for k, v in dict(result.get("unserved", {})).items()},
        detail=detail,
        duration_s=duration,
    )


def _interpreter(python: str) -> str:
    """``python`` as an absolute path when it is a relative path (the runs start in the
    project root, not the caller's directory); a bare name is looked up on ``PATH``."""
    if os.sep in python or (os.altsep is not None and os.altsep in python):
        return os.path.abspath(python)
    return shutil.which(python) or python


def _read_result(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _tail(path: Path) -> str:
    try:
        text = path.read_bytes()[-_DETAIL_CHARS:].decode("utf-8", errors="replace").strip()
    except OSError:
        return "<unavailable>"
    return " ".join(text.split()) or "<empty>"
