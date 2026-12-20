"""``SubprocessExecutor``: run user functions in a resource-limited worker process.

Implements the :class:`~custodes.runtime.base.FunctionExecutor` port
(ARCHITECTURE.md §4.5, ADR 0005).  One worker process
(``sys.executable -P -m custodes.runtime.worker``) runs all jobs of a batch;
the protocol is documented in :mod:`custodes.runtime.worker`.

Failure handling:

* A failing call (exception, per-call timeout, unserialisable return value) or
  a module that fails to import is reported by the worker as an outcome; the
  worker carries on with the next input or job.
* If the worker dies (signal, ``os._exit``, memory exhaustion that ends the
  process, a call stuck in C code ended by the worker's watchdog) or exceeds
  ``exec_total_timeout_s``, every call it reported before dying keeps its
  result (the worker reports each call as it finishes).  Jobs that had not
  started are retried each in a worker process of their own, and so is a job
  that was running but was not the first job of the dead worker (earlier jobs
  may have caused the death).  When the job that was running is the first job
  of its worker, the death is charged to what was running:

  - a *call*: a crash makes that input ``status="error"`` with the reason (e.g.
    ``"worker crashed: signal 9 (SIGKILL)"``); a watchdog stall makes it
    ``status="timeout"`` (``"call did not finish within 2 s and could not be
    interrupted (the worker stalled)"``).  The inputs after it are resumed in
    a new worker, until the job has killed :data:`MAX_WORKER_DEATHS_PER_JOB`
    workers; the inputs left then are *not run*.
  - the *module load*: every input of the job fails with ``"import failed:
    ..."``.
  - the wall-clock limit: the input that was running and the ones after it
    are *not run* (the limit bounds the work of a job; the slowness is not
    the fault of the call that happened to be running).

  A *not run* outcome has ``status="error"`` and an ``error`` starting with
  :data:`~custodes.runtime.base.NOT_RUN_PREFIX`; it is no evidence about the
  function (:func:`~custodes.runtime.base.is_not_run`).
* :class:`~custodes.errors.ExecutionError` is raised only when a worker cannot
  be started at all: no interpreter, the worker fails before running any user
  code (e.g. ``exec_memory_mb`` is below the address space the bare worker
  already uses -- about 250 MB on glibc systems, most of it the mapped locale
  archive), a job's inputs cannot be encoded for it (nested deeper than
  :data:`~custodes.runtime.worker.MAX_RESULT_DEPTH`), or the configuration's
  ``exec_*`` limits are outside the ranges :class:`~custodes.config.AuditConfig`
  validates (only possible when validation was bypassed, e.g. by
  ``model_copy(update=...)``).

Processes that user code starts are ended with the worker: those in its
process group by ``killpg``, and -- on Linux, best effort -- those that left
the group (``start_new_session=True``, double forks) by a scan of ``/proc`` for
the random :data:`SANDBOX_TOKEN_ENV` value every worker's environment carries
(a process that clears its environment is not found).

Inside a :func:`~custodes.cancellation.cancellation_scope`, cancelling the
token kills the worker at once (with the processes it started, as above) and
:meth:`SubprocessExecutor.run` raises
:class:`~custodes.errors.OperationCancelled` instead of returning outcomes.

The sandbox limits resources; it is not a security boundary (no filesystem or
network isolation).
"""

from __future__ import annotations

import json
import math
import os
import secrets
import select
import signal
import site
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from custodes.cancellation import current_token
from custodes.config import (
    MAX_EXEC_MEMORY_MB,
    MAX_EXEC_TIMEOUT_S,
    MIN_EXEC_MEMORY_MB,
    AuditConfig,
)
from custodes.contracts import RUNTIME_CHECK_ENV
from custodes.errors import ExecutionError
from custodes.runtime.base import NOT_RUN_PREFIX, ExecOutcome, ExecutionJob
from custodes.runtime.worker import (
    PROTOCOL_VERSION,
    WATCHDOG_FILE_NAME,
    UnserialisableValueError,
    decode_value,
    encode_value,
)

WORKER_MODULE = "custodes.runtime.worker"
"""Module run with ``python -m`` as the worker process."""

MIN_LOAD_TIMEOUT_S = 5.0
"""Lower bound of the time limit for executing a module's top-level code."""

LOAD_TIMEOUT_FACTOR = 10.0
"""The module-load limit is this many per-call limits (at least :data:`MIN_LOAD_TIMEOUT_S`)."""

CPU_LIMIT_EXTRA_S = 30
"""``RLIMIT_CPU`` of a worker is its wall-clock limit plus this many seconds."""

SANDBOX_TOKEN_ENV = "CUSTODES_SANDBOX_TOKEN"
"""Environment variable holding a random per-worker token, inherited by every
process user code starts; the parent ends the processes that still carry it."""

MAX_WORKER_DEATHS_PER_JOB = 3
"""Worker deaths charged to the calls of one job before its remaining inputs are not run."""

_STDERR_TAIL_BYTES = 2000

_MAX_POLL_S = 86_400.0
"""Longest single ``poll()`` while waiting for a worker (the wait continues after it)."""


def module_load_timeout(config: AuditConfig) -> float:
    """Time limit for running a module's top-level code in the worker.

    ``max(MIN_LOAD_TIMEOUT_S, LOAD_TIMEOUT_FACTOR * exec_timeout_s)``, capped at
    ``exec_total_timeout_s``.  A module that does not finish loading in time
    counts as a failed import.
    """
    limit = max(MIN_LOAD_TIMEOUT_S, LOAD_TIMEOUT_FACTOR * config.exec_timeout_s)
    return min(limit, config.exec_total_timeout_s)


@dataclass
class _Progress:
    """How far a job got in a worker that died: was its module loaded, which calls finished."""

    loaded: bool = False
    outcomes: list[ExecOutcome] = field(default_factory=list)


@dataclass
class _WorkerRun:
    """What one worker process reported before it ended."""

    outcomes: dict[int, list[ExecOutcome]] = field(default_factory=dict)
    progress: dict[int, _Progress] = field(default_factory=dict)
    failure: str = ""
    timed_out: bool = False
    stalled: bool = False


@dataclass
class _Task:
    """The inputs of one job still to run (from ``start``) and its results so far."""

    index: int
    start: int = 0
    outcomes: list[ExecOutcome] = field(default_factory=list)
    deaths: int = 0


class SubprocessExecutor:
    """Runs jobs in a separate, resource-limited Python process.

    Limits come from the configuration: ``exec_timeout_s`` per call (module
    top-level code gets :func:`module_load_timeout`), ``exec_memory_mb`` as the
    worker's address-space limit, ``exec_total_timeout_s`` as the wall-clock
    limit of each worker process.  Results are deterministic for deterministic
    user code: the worker runs with ``PYTHONHASHSEED=0`` and ``random`` is
    seeded with 0 before each module is loaded.  The worker runs with
    ``CUSTODES_RUNTIME_CHECK=0`` (contract decorators are inert) and
    ``PYTHONDONTWRITEBYTECODE=1``.

    How a module is loaded (its import root, ``__package__``, the standard
    streams user code sees) is described in :mod:`custodes.runtime.worker`.

    Known limits: modules run from a temporary copy, so ``__file__`` names the
    copy (the working directory is the original module's directory, and
    ``sys.path[0]`` that directory or, inside a package, the package root
    followed by that directory).  Modules imported from these directories are
    unloaded between jobs, so every job imports them afresh (unless a directory
    is a standard-library or site-packages directory); other state that user
    code leaves behind in the
    interpreter (modules imported from elsewhere, ``os.environ``, builtins) is
    shared by the jobs of one worker.
    """

    def __init__(self, config: AuditConfig) -> None:
        """Create an executor with the execution limits of ``config``."""
        self._config = config

    @property
    def config(self) -> AuditConfig:
        """The configuration whose ``exec_*`` limits this executor applies."""
        return self._config

    def run(self, jobs: Sequence[ExecutionJob]) -> list[list[ExecOutcome]]:
        """Run every job; return one outcome per input, in job and input order.

        Raises:
            ExecutionError: if a worker process cannot be started, a job's
                inputs cannot be encoded for it, or the configuration's
                ``exec_*`` limits are outside their validated ranges (possible
                only when validation was bypassed, e.g. by
                ``model_copy(update=...)``).
        """
        tasks = {index: _Task(index) for index, job in enumerate(jobs) if job.inputs}
        if tasks:
            _check_limits(self._config)
            retry = self._run_shared(jobs, list(tasks.values()))
            for task in retry:
                self._run_alone(jobs, task)
        return [tasks[index].outcomes if index in tasks else [] for index, _ in enumerate(jobs)]

    def _run_shared(self, jobs: Sequence[ExecutionJob], tasks: list[_Task]) -> list[_Task]:
        """Run ``tasks`` in one worker; return the tasks that must run again on their own."""
        run = self._run_worker(jobs, tasks)
        retry: list[_Task] = []
        for position, task in enumerate(tasks):
            complete = run.outcomes.get(task.index)
            if complete is not None:
                task.outcomes.extend(complete)
                continue
            progress = run.progress.get(task.index, _Progress())
            task.outcomes.extend(progress.outcomes)
            task.start += len(progress.outcomes)
            if task.start >= len(jobs[task.index].inputs):
                continue
            if position == 0 and self._charge(jobs, task, run, progress):
                continue
            retry.append(task)
        return retry

    def _run_alone(self, jobs: Sequence[ExecutionJob], task: _Task) -> None:
        """Run ``task`` in workers of its own until every input has an outcome."""
        total = len(jobs[task.index].inputs)
        while task.start < total:
            run = self._run_worker(jobs, [task])
            complete = run.outcomes.get(task.index)
            if complete is not None:
                task.outcomes.extend(complete)
                return
            progress = run.progress.get(task.index, _Progress())
            task.outcomes.extend(progress.outcomes)
            task.start += len(progress.outcomes)
            if task.start < total and self._charge(jobs, task, run, progress):
                return

    def _charge(
        self, jobs: Sequence[ExecutionJob], task: _Task, run: _WorkerRun, progress: _Progress
    ) -> bool:
        """Charge the death of ``run`` (``task`` ran first in it) to what was running.

        Records the outcome of the input that was running (or of every input,
        for a failed load) and advances ``task``; returns whether the task is
        finished, i.e. no input of it is to be resumed.
        """
        remaining = len(jobs[task.index].inputs) - task.start
        config = self._config
        if not progress.loaded:
            if run.timed_out:
                reason = (
                    f"import failed: the worker exceeded the wall-clock limit of "
                    f"{config.exec_total_timeout_s:g} s (exec_total_timeout_s) while loading "
                    "the module"
                )
            elif run.stalled:
                reason = (
                    f"import failed: module code did not finish within "
                    f"{module_load_timeout(config):g} s and could not be interrupted "
                    "(the worker stalled)"
                )
            else:
                reason = f"import failed: {run.failure}"
            task.outcomes.extend(
                ExecOutcome(status="error", error=reason) for _ in range(remaining)
            )
            task.start += remaining
            return True
        if run.timed_out:
            reason = (
                f"{NOT_RUN_PREFIX}the worker exceeded the wall-clock limit of "
                f"{config.exec_total_timeout_s:g} s (exec_total_timeout_s) before this call "
                "finished"
            )
            task.outcomes.extend(
                ExecOutcome(status="error", error=reason) for _ in range(remaining)
            )
            task.start += remaining
            return True
        if run.stalled:
            task.outcomes.append(
                ExecOutcome(
                    status="timeout",
                    error=(
                        f"call did not finish within {config.exec_timeout_s:g} s and could not "
                        "be interrupted (the worker stalled)"
                    ),
                )
            )
        else:
            task.outcomes.append(ExecOutcome(status="error", error=run.failure))
        task.start += 1
        task.deaths += 1
        left = remaining - 1
        if left and task.deaths >= MAX_WORKER_DEATHS_PER_JOB:
            reason = (
                f"{NOT_RUN_PREFIX}the worker died {task.deaths} times on earlier inputs of this job"
            )
            task.outcomes.extend(ExecOutcome(status="error", error=reason) for _ in range(left))
            task.start += left
        return task.start >= len(jobs[task.index].inputs)

    # -- one worker process --------------------------------------------------

    def _run_worker(self, jobs: Sequence[ExecutionJob], tasks: Sequence[_Task]) -> _WorkerRun:
        """Run the remaining inputs of ``tasks`` in one fresh worker process."""
        with tempfile.TemporaryDirectory(
            prefix="custodes-sandbox-", ignore_cleanup_errors=True
        ) as scratch:
            request_path = os.path.join(scratch, "request.json")
            output_path = os.path.join(scratch, "stdout.jsonl")
            errors_path = os.path.join(scratch, "stderr.log")
            with open(request_path, "w", encoding="ascii") as handle:
                json.dump(
                    self._request(jobs, tasks, scratch), handle, allow_nan=True, ensure_ascii=True
                )
            with (
                open(request_path, "rb") as stdin,
                open(output_path, "wb") as stdout,
                open(errors_path, "wb") as stderr,
            ):
                returncode, timed_out = self._execute(stdin, stdout, stderr, scratch)
            stalled = _non_empty(os.path.join(scratch, WATCHDOG_FILE_NAME))
            counts = {task.index: len(jobs[task.index].inputs) - task.start for task in tasks}
            ready, outcomes = _read_output(output_path, counts)
            progress = _read_progress(output_path, counts)
            failure = self._failure_reason(returncode, timed_out=timed_out, stalled=stalled)
            if not ready:
                raise ExecutionError(
                    f"the sandbox worker failed before running any user code ({failure}); "
                    f"stderr: {_tail(errors_path)}"
                )
            return _WorkerRun(
                outcomes=outcomes,
                progress=progress,
                failure=failure,
                timed_out=timed_out,
                stalled=stalled and not timed_out,
            )

    def _request(
        self, jobs: Sequence[ExecutionJob], tasks: Sequence[_Task], scratch: str
    ) -> dict[str, Any]:
        config = self._config
        return {
            "protocol": PROTOCOL_VERSION,
            "timeout_s": config.exec_timeout_s,
            "load_timeout_s": module_load_timeout(config),
            "memory_mb": config.exec_memory_mb,
            "cpu_s": math.ceil(config.exec_total_timeout_s) + CPU_LIMIT_EXTRA_S,
            "scratch_dir": scratch,
            "jobs": [
                _job_message(task.index, jobs[task.index], task.start, _timeouts(task.outcomes))
                for task in tasks
            ],
        }

    def _execute(self, stdin: Any, stdout: Any, stderr: Any, cwd: str) -> tuple[int, bool]:
        """Start the worker, wait for it (bounded) and clean up its process group."""
        if not sys.executable:
            raise ExecutionError("cannot start the sandbox worker: sys.executable is unknown")
        cancellation = current_token()
        if cancellation is not None:
            cancellation.raise_if_cancelled()  # start no worker for a cancelled call
        command = [sys.executable, "-P", "-m", WORKER_MODULE]
        token = secrets.token_hex(16)
        env = _worker_environment()
        env[SANDBOX_TOKEN_ENV] = token
        try:
            process = subprocess.Popen(
                command,
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                cwd=cwd,
                env=env,
                close_fds=True,
                start_new_session=True,
            )
        except (OSError, ValueError) as exc:
            raise ExecutionError(f"cannot start the sandbox worker {command}: {exc}") from exc
        timed_out = False
        try:
            with (
                cancellation.interrupter(process.kill)
                if cancellation is not None
                else nullcontext()
            ):
                timed_out = not _wait_for_exit(process, self._config.exec_total_timeout_s)
        finally:
            # Also ends processes user code started (same session/process group).
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            _kill_marked_processes(f"{SANDBOX_TOKEN_ENV}={token}".encode("ascii"))
        if cancellation is not None:
            # A worker killed by a cancellation did not crash: report no outcome at all.
            cancellation.raise_if_cancelled()
        return process.returncode, timed_out

    def _failure_reason(self, returncode: int, *, timed_out: bool, stalled: bool) -> str:
        """Why a worker ended without reporting every job (deterministic text)."""
        config = self._config
        if timed_out:
            return f"worker exceeded the wall-clock limit of {config.exec_total_timeout_s:g} s"
        if stalled:
            return "worker stalled: user code could not be interrupted at its time limit"
        if returncode < 0:
            return f"worker crashed: signal {-returncode} ({_signal_name(-returncode)})"
        return f"worker crashed: exit code {returncode}"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _check_limits(config: AuditConfig) -> None:
    """Refuse ``exec_*`` limits outside the ranges :class:`AuditConfig` validates.

    Such values reach the executor only through unvalidated copies; they would
    overflow the worker's timers or ``setrlimit`` (or ``math.ceil`` here).

    Raises:
        ExecutionError: naming the first offending limit.
    """
    for name in ("exec_timeout_s", "exec_total_timeout_s"):
        value: object = getattr(config, name)
        if not (
            isinstance(value, int | float)
            and not isinstance(value, bool)
            and 0 < value <= MAX_EXEC_TIMEOUT_S  # false for NaN
        ):
            raise ExecutionError(
                f"cannot start the sandbox worker: {name}={value!r} is not a number of seconds "
                f"above 0 and at most {MAX_EXEC_TIMEOUT_S:g} (MAX_EXEC_TIMEOUT_S)"
            )
    memory: object = config.exec_memory_mb
    if not (
        isinstance(memory, int)
        and not isinstance(memory, bool)
        and MIN_EXEC_MEMORY_MB <= memory <= MAX_EXEC_MEMORY_MB
    ):
        raise ExecutionError(
            f"cannot start the sandbox worker: exec_memory_mb={memory!r} is not an integer "
            f"from {MIN_EXEC_MEMORY_MB} to {MAX_EXEC_MEMORY_MB} (MAX_EXEC_MEMORY_MB)"
        )


def _timeouts(outcomes: Sequence[ExecOutcome]) -> int:
    """How many of ``outcomes`` exceeded the per-call time limit (timeouts and stalls)."""
    return sum(1 for outcome in outcomes if outcome.status == "timeout")


def _job_message(
    index: int, job: ExecutionJob, start: int = 0, timeouts: int = 0
) -> dict[str, Any]:
    """The wire form of one job from input ``start`` on (encoded, ``module_path`` absolute).

    ``timeouts`` calls of the job already timed out in earlier workers; they count
    towards its ``max_timeouts``.
    """
    try:
        inputs = [
            {name: encode_value(value, allow_dicts=True) for name, value in arguments.items()}
            for arguments in job.inputs[start:]
        ]
    except (UnserialisableValueError, RecursionError) as exc:
        raise ExecutionError(f"inputs of job {index} cannot be sent to the worker: {exc}") from exc
    return {
        "job": index,
        "module_source": job.module_source,
        "function_name": job.function_name,
        "module_path": os.path.abspath(job.module_path) if job.module_path else None,
        "inputs": inputs,
        "max_timeouts": job.max_timeouts,
        "timeouts": timeouts,
    }


def _messages(path: str) -> Iterator[dict[str, Any]]:
    """The JSON objects of the worker's stdout (damaged lines are skipped)."""
    with open(path, "rb") as handle:
        for raw in handle:
            try:
                message = json.loads(raw)
            except ValueError:
                continue  # a line cut short by a crash
            if isinstance(message, dict):
                yield message


def _read_progress(path: str, counts: Mapping[int, int]) -> dict[int, _Progress]:
    """Per job: was its module loaded, and the outcomes of its first finished calls.

    ``counts`` maps each job index sent to the worker to its number of inputs.
    Only consecutive ``call`` lines from input 0 count (calls run in order).
    """
    progress: dict[int, _Progress] = {}
    for message in _messages(path):
        index = message.get("job")
        if not isinstance(index, int) or index not in counts:
            continue
        if message.get("t") == "loaded":
            progress.setdefault(index, _Progress()).loaded = True
        elif message.get("t") == "call":
            entry = progress.setdefault(index, _Progress())
            if message.get("k") != len(entry.outcomes) or len(entry.outcomes) >= counts[index]:
                continue
            parsed = _parse_outcomes([message.get("o")], 1)
            if parsed is not None:
                entry.outcomes.extend(parsed)
    return progress


def _read_output(path: str, counts: Mapping[int, int]) -> tuple[bool, dict[int, list[ExecOutcome]]]:
    """Parse the worker's stdout: was it ready, and the outcomes of each finished job.

    ``counts`` maps each job index sent to the worker to its number of inputs.
    """
    ready = False
    outcomes: dict[int, list[ExecOutcome]] = {}
    for message in _messages(path):
        if message.get("t") == "ready":
            ready = True
        elif message.get("t") == "job":
            index = message.get("job")
            if isinstance(index, int) and index in counts and index not in outcomes:
                parsed = _parse_outcomes(message.get("outcomes"), counts[index])
                if parsed is not None:
                    outcomes[index] = parsed
    return ready, outcomes


def _parse_outcomes(raw: object, count: int) -> list[ExecOutcome] | None:
    """Validate one job line's outcomes; ``None`` if it is malformed."""
    if not isinstance(raw, list) or len(raw) != count:
        return None
    parsed: list[ExecOutcome] = []
    try:
        for item in raw:
            status, value, error = item
            parsed.append(ExecOutcome(status=status, value=decode_value(value), error=error))
    except (TypeError, ValueError, ValidationError):
        return None
    return parsed


def _worker_environment() -> dict[str, str]:
    """The parent's environment plus the variables the worker contract requires."""
    env = dict(os.environ)
    env[RUNTIME_CHECK_ENV] = "0"
    env["PYTHONHASHSEED"] = "0"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    root = _package_root()
    if root not in _site_directories():
        # Make this very copy of custodes importable even when the parent got
        # it from a runtime sys.path entry the child would not inherit.
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = f"{existing}{os.pathsep}{root}" if existing else root
    return env


def _package_root() -> str:
    import custodes

    return os.path.dirname(os.path.dirname(os.path.abspath(custodes.__file__)))


def _site_directories() -> set[str]:
    directories = set(site.getsitepackages())
    with suppress(AttributeError):
        directories.add(site.getusersitepackages())
    return {os.path.abspath(directory) for directory in directories}


def _wait_for_exit(process: subprocess.Popen[bytes], timeout: float) -> bool:
    """Wait until ``process`` exits or ``timeout`` seconds pass; return whether it exited.

    On Linux the wait ends when the process exits (it polls a pidfd).
    ``Popen.wait(timeout=...)`` checks with sleeps of up to 50 ms instead, which
    added up to 50 ms to every worker run; it remains the fallback where pidfds
    are unavailable.
    """
    try:
        pidfd = os.pidfd_open(process.pid)
    except (AttributeError, OSError):  # pragma: no cover - non-Linux or kernel < 5.3
        pidfd = None
    if pidfd is None:  # pragma: no cover - see above
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return False
        return True
    deadline = time.monotonic() + timeout
    try:
        poller = select.poll()
        poller.register(pidfd, select.POLLIN)
        while True:  # in slices: poll() takes at most 2**31 - 1 ms (about 24 days)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if poller.poll(math.ceil(min(remaining, _MAX_POLL_S) * 1000)):  # EINTR: retried
                break
    finally:
        os.close(pidfd)
    process.wait()  # it has exited: this only reaps it
    return True


def _environments_of_other_users_are_unreadable() -> bool:
    """Whether this process has no effective capabilities (and is not root).

    Then ``/proc/<pid>/environ`` of a process owned by another user cannot be
    read, so :func:`_kill_marked_processes` need not try.
    """
    if os.getuid() == 0 or os.geteuid() == 0:
        return False
    try:
        with open("/proc/self/status", encoding="ascii", errors="replace") as handle:
            for line in handle:
                if line.startswith("CapEff:"):
                    return int(line.split()[1], 16) == 0
    except (OSError, ValueError, IndexError):
        pass
    return False


def _kill_marked_processes(marker: bytes) -> None:
    """SIGKILL every process of this user whose environment contains ``marker``.

    Linux only (``/proc``), best effort: processes of other users cannot be
    read, and two passes catch children forked while the first one ran.  An
    unprivileged parent skips the processes of other users by their owner
    (a ``stat`` costs about half a failed ``open`` of their environment).
    """
    if not os.path.isdir("/proc"):  # pragma: no cover - non-Linux platform
        return
    own = os.getpid()
    owner = os.getuid() if _environments_of_other_users_are_unreadable() else None
    for _ in range(2):
        found = False
        for entry in os.listdir("/proc"):
            if not entry.isdigit() or int(entry) == own:
                continue
            if owner is not None:
                try:
                    if os.stat(f"/proc/{entry}").st_uid != owner:
                        continue
                except OSError:
                    continue
            try:
                with open(f"/proc/{entry}/environ", "rb") as handle:
                    environment = handle.read()
            except OSError:
                continue
            if b"\0" + marker + b"\0" in b"\0" + environment + b"\0":
                found = True
                with suppress(OSError):
                    os.kill(int(entry), signal.SIGKILL)
        if not found:
            return


def _signal_name(number: int) -> str:
    try:
        return signal.Signals(number).name
    except ValueError:
        return "unknown signal"


def _non_empty(path: str) -> bool:
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


def _tail(path: str) -> str:
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - _STDERR_TAIL_BYTES))
            text = handle.read().decode("utf-8", errors="replace").strip()
    except OSError:
        return "<unavailable>"
    return text or "<empty>"
