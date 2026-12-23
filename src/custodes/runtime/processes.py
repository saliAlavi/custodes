"""Starting, waiting for and ending worker processes (shared by the sandbox and the pytest runner).

Both :mod:`custodes.runtime.sandbox` and :mod:`custodes.runtime.pytest_runner` start a
process with :func:`start_contained` so that it can be ended together with every process
it starts, by the means the sandbox mode has (:mod:`custodes.runtime.capabilities`):

* POSIX: the process starts in a new session (its own process group), and the group is
  killed with ``SIGKILL``; in ``linux-rlimit`` mode every process of the same user whose
  environment carries the run's random token is killed too (children that left the
  group; best effort, through ``/proc``).
* Windows: the process is placed in a job object (:mod:`custodes.runtime.windows_job`)
  that is terminated, and closed, when the run ends; where no job can be made,
  ``taskkill /F /T`` ends the process tree.
"""

from __future__ import annotations

import dataclasses
import math
import os
import select
import signal
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from typing import IO, Any

from custodes.runtime.capabilities import SandboxCapabilities

__all__ = [
    "JOB_EXIT_WAIT_S",
    "ContainedProcess",
    "kill_marked_processes",
    "signal_name",
    "start_contained",
    "wait_for_exit",
]

_TASKKILL_TIMEOUT_S = 30.0
"""Longest wait for ``taskkill`` (Windows, where no job object could be made)."""

JOB_EXIT_WAIT_S = 10.0
"""Longest wait for a terminated Windows job's processes to end (then the job is closed)."""

_MAX_POLL_S = 86_400.0
"""Longest single ``poll()`` wait (``poll`` takes at most ``2**31 - 1`` ms)."""


def wait_for_exit(process: subprocess.Popen[bytes], timeout: float) -> bool:
    """Wait until ``process`` exits or ``timeout`` seconds pass; return whether it exited.

    On Linux the wait ends when the process exits (it polls a pidfd).
    ``Popen.wait(timeout=...)`` checks with sleeps of up to 50 ms instead, which
    added up to 50 ms to every worker run; it remains the fallback where pidfds
    are unavailable, in slices of at most a day (Windows takes at most about 49
    days in one wait).
    """
    deadline = time.monotonic() + timeout
    if sys.platform.startswith("linux"):
        exited = _wait_on_pidfd(process, deadline)
        if exited is not None:
            return exited
    return _wait_in_slices(process, deadline)


def _wait_in_slices(process: subprocess.Popen[bytes], deadline: float) -> bool:
    """:func:`wait_for_exit` with ``Popen.wait`` (where there is no pidfd)."""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return process.poll() is not None
        try:
            process.wait(timeout=min(remaining, _MAX_POLL_S))
        except subprocess.TimeoutExpired:
            continue
        return True


if sys.platform.startswith("linux"):

    def _wait_on_pidfd(process: subprocess.Popen[bytes], deadline: float) -> bool | None:
        """:func:`wait_for_exit` with a pidfd (``None``: none available).

        There is none when the kernel is older than 5.3, or when this CPython was
        built without ``os.pidfd_open`` (some builds are, such as uv's 3.12 one).
        """
        pidfd_open = getattr(os, "pidfd_open", None)
        if pidfd_open is None:
            return None
        try:
            pidfd: int = pidfd_open(process.pid)
        except OSError:  # pragma: no cover - kernel older than 5.3
            return None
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


class ContainedProcess:
    """A process started by :func:`start_contained`, and the means to end all it started."""

    def __init__(
        self,
        process: subprocess.Popen[bytes],
        capabilities: SandboxCapabilities,
        marker: bytes | None,
        job: Any = None,
    ) -> None:
        """Wrap ``process``; ``job`` is its Windows job object, if it has one."""
        self.process = process
        self._capabilities = capabilities
        self._marker = marker
        self._job = job

    @property
    def capabilities(self) -> SandboxCapabilities:
        """The isolation this process has: the mode's, without the job object where none
        could be made (then ``taskkill /T`` ends it)."""
        if self._capabilities.job_objects and self._job is None:
            return dataclasses.replace(self._capabilities, job_objects=False)
        return self._capabilities

    def wait(self, timeout: float) -> bool:
        """Wait at most ``timeout`` seconds for the process to exit; return whether it did."""
        return wait_for_exit(self.process, timeout)

    def kill(self) -> None:
        """End the process and the processes it started, now (safe to call more than once)."""
        if self._capabilities.process_groups:
            if sys.platform != "win32":
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(self.process.pid, signal.SIGKILL)
            return
        if self._job is not None:
            self._job.terminate()
        elif self.process.poll() is None:
            _taskkill_tree(self.process.pid)
        with suppress(OSError):
            self.process.kill()

    def finish(self) -> None:
        """End whatever is left of the run and reap the process.

        The process group (or job, or process tree) is killed, the process is waited
        for, and in ``linux-rlimit`` mode the processes carrying the run's token are
        killed too.  A job object is waited for until its processes have ended (at most
        :data:`JOB_EXIT_WAIT_S`), so the files they held can be deleted, and closed.
        """
        try:
            self.kill()
            self.process.wait()
            if self._job is not None:
                self._job.wait_until_empty(JOB_EXIT_WAIT_S)
            if self._marker is not None and self._capabilities.token_scan:
                kill_marked_processes(self._marker)
        finally:
            if self._job is not None:
                self._job.close()
                self._job = None


def start_contained(
    command: Sequence[str],
    capabilities: SandboxCapabilities,
    *,
    stdin: int | IO[Any] | None,
    stdout: int | IO[Any] | None,
    stderr: int | IO[Any] | None,
    cwd: str | os.PathLike[str] | None,
    env: Mapping[str, str],
    marker: bytes | None = None,
    pass_fds: Sequence[int] = (),
) -> ContainedProcess:
    """Start ``command`` so that it can be ended with every process it starts.

    ``marker`` (``NAME=value`` of an environment variable in ``env``) lets
    :meth:`ContainedProcess.finish` find processes that left the process group, in
    ``linux-rlimit`` mode.  ``pass_fds`` are kept open in the child (POSIX only).

    Raises:
        OSError: if the process cannot be started.
        ValueError: for arguments ``subprocess.Popen`` rejects, or ``pass_fds`` on Windows.
    """
    if not capabilities.process_groups:
        if pass_fds:
            raise ValueError("pass_fds needs POSIX process groups")
        process = subprocess.Popen(
            list(command),
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            cwd=cwd,
            env=dict(env),
            close_fds=True,
            creationflags=_NEW_PROCESS_GROUP,
        )
        return ContainedProcess(process, capabilities, marker, _job_for(process, capabilities))
    process = subprocess.Popen(
        list(command),
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        cwd=cwd,
        env=dict(env),
        close_fds=True,
        pass_fds=tuple(pass_fds),
        start_new_session=True,
    )
    return ContainedProcess(process, capabilities, marker)


_NEW_PROCESS_GROUP: int = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
"""Windows: the run gets no console Ctrl+C meant for Custodes (POSIX: unused, 0)."""


def _job_for(process: subprocess.Popen[bytes], capabilities: SandboxCapabilities) -> Any:
    """A Windows job object holding ``process``, or ``None`` (then ``taskkill`` is used)."""
    if sys.platform == "win32":
        if not capabilities.job_objects:
            return None
        from custodes.runtime.windows_job import Job

        try:
            job = Job()
        except OSError:
            return None
        try:
            job.assign(process.pid)
        except OSError:
            job.close()
            return None
        return job
    else:  # noqa: RET505 - both branches are platform-guarded, so mypy checks neither as dead
        return None


def _taskkill_tree(pid: int) -> None:
    """End process ``pid`` and its descendants with ``taskkill /F /T`` (Windows)."""
    with suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_TASKKILL_TIMEOUT_S,
            check=False,
        )


def _environments_of_other_users_are_unreadable() -> bool:
    """Whether this process has no effective capabilities (and is not root).

    Then ``/proc/<pid>/environ`` of a process owned by another user cannot be
    read, so :func:`kill_marked_processes` need not try.
    """
    if sys.platform != "win32":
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


def kill_marked_processes(marker: bytes) -> None:
    """SIGKILL every process of this user whose environment contains ``marker``.

    Linux only (``/proc``), best effort: processes of other users cannot be
    read, and two passes catch children forked while the first one ran.  An
    unprivileged parent skips the processes of other users by their owner
    (a ``stat`` costs about half a failed ``open`` of their environment).
    """
    if sys.platform != "win32":
        _kill_marked(marker)


if sys.platform != "win32":

    def _kill_marked(marker: bytes) -> None:
        """The POSIX part of :func:`kill_marked_processes`."""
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


def signal_name(number: int) -> str:
    """The name of signal ``number`` (``SIGKILL``), or ``"unknown signal"``."""
    try:
        return signal.Signals(number).name
    except ValueError:
        return "unknown signal"
