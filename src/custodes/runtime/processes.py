"""Waiting for and ending worker processes (shared by the sandbox and the pytest runner).

Both :mod:`custodes.runtime.sandbox` and :mod:`custodes.runtime.pytest_runner` start a
process in a new session (its own process group), wait for it with a bound, kill the group
with ``SIGKILL``, and -- on Linux, best effort -- every process of the same user whose
environment carries the run's random token (children that left the group).
"""

from __future__ import annotations

import math
import os
import select
import signal
import subprocess
import time
from contextlib import suppress

__all__ = ["kill_marked_processes", "signal_name", "wait_for_exit"]

_MAX_POLL_S = 86_400.0
"""Longest single ``poll()`` wait (``poll`` takes at most ``2**31 - 1`` ms)."""


def wait_for_exit(process: subprocess.Popen[bytes], timeout: float) -> bool:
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
    read, so :func:`kill_marked_processes` need not try.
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


def kill_marked_processes(marker: bytes) -> None:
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


def signal_name(number: int) -> str:
    """The name of signal ``number`` (``SIGKILL``), or ``"unknown signal"``."""
    try:
        return signal.Signals(number).name
    except ValueError:
        return "unknown signal"
