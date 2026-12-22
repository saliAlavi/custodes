"""What isolation the sandbox can give on this platform (ADR 0024).

Custodes runs user code in two places: the sandbox worker of
:class:`~custodes.runtime.sandbox.SubprocessExecutor` (the engines that execute
implementations and mutants) and the test runs of
:class:`~custodes.runtime.pytest_runner.PytestRunner` (``custodes audit-tests``).
Both ask this module which mechanisms to use, and every report that ran code says
which **sandbox mode** it ran in, so that its isolation is never overstated:

``linux-rlimit`` (Linux)
    The strictest mode: an address-space limit (``RLIMIT_AS``, ``exec_memory_mb``),
    a CPU-time limit (``RLIMIT_CPU``), no core dumps, call time limits by
    ``setitimer`` (a signal also interrupts a blocking system call), and clean-up of
    every process user code starts: its process group, then every process whose
    environment carries the run's random token (a scan of ``/proc``).
``posix-basic`` (macOS and other POSIX systems)
    The CPU-time limit, no core dumps, ``setitimer`` time limits and process-group
    clean-up.  There is no memory limit (macOS does not enforce ``RLIMIT_AS``), and a
    process that leaves the process group (a new session, a double fork) is not
    ended.
``subprocess-timeout`` (Windows)
    Wall-clock limits only: no memory or CPU-time limit.  A timer thread interrupts a
    call at its time limit; a call blocked in a system call is ended by the worker's
    watchdog instead (it still counts as a time-out).  Processes are ended with a
    Windows job object, which also ends the processes user code started; where no job
    object can be made, ``taskkill /T`` ends the process tree, which misses processes
    whose parent has already exited.

Every mode keeps the wall-clock limits, the per-call time limits and the watchdog, so
the verdicts are the same wherever the code behaves the same; what a weaker mode
loses is protection against code that exhausts memory or leaves processes behind.

A weaker mode than the platform's own can be requested (``AuditConfig.sandbox_mode``,
``--sandbox-mode``), to see what a report says on another platform or to make every
machine run alike; a stronger one is an error.  This module imports only the standard
library, and nothing that a platform lacks.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import Final, Literal, get_args

from custodes.errors import SandboxModeError

__all__ = [
    "SANDBOX_MODES",
    "PlatformFeatures",
    "ProcessCleanup",
    "SandboxCapabilities",
    "SandboxMode",
    "SandboxModeError",
    "current_features",
    "sandbox_capabilities",
    "strongest_mode",
]

SandboxMode = Literal["linux-rlimit", "posix-basic", "subprocess-timeout"]
"""The isolation a run of user code had, strongest first (see the module docstring)."""

SANDBOX_MODES: Final[tuple[SandboxMode, ...]] = get_args(SandboxMode)
"""Every sandbox mode, strongest first."""

ProcessCleanup = Literal["process-group-and-token-scan", "process-group", "job-object", "taskkill"]
"""How the processes of a run are ended."""


@dataclass(frozen=True)
class PlatformFeatures:
    """The operating-system mechanisms the sandbox can use here.

    Attributes:
        platform: ``sys.platform``.
        resource_limits: ``setrlimit`` with ``RLIMIT_CPU`` (POSIX).
        enforced_address_space_limit: The kernel enforces ``RLIMIT_AS`` (Linux; macOS
            accepts the call and ignores it).
        interval_timer: ``signal.setitimer`` with ``SIGALRM`` (POSIX).
        process_groups: ``os.killpg`` and ``start_new_session`` (POSIX).
        token_scan: ``/proc/<pid>/environ`` can be read (Linux).
        job_objects: Windows job objects can be created.
    """

    platform: str
    resource_limits: bool
    enforced_address_space_limit: bool
    interval_timer: bool
    process_groups: bool
    token_scan: bool
    job_objects: bool


@dataclass(frozen=True)
class SandboxCapabilities:
    """What a sandbox mode does on this platform.

    Attributes:
        mode: The sandbox mode.
        memory_limit: The address-space limit (``exec_memory_mb``) applies.
        cpu_limit: The CPU-time limit applies.
        signal_timeouts: Calls are interrupted by ``setitimer`` (else by a timer thread).
        process_groups: Runs start in a new session and their process group is killed.
        token_scan: Processes that left the group are found by their token (``/proc``).
        job_objects: Runs are placed in a Windows job object (``taskkill /T`` where that
            fails).
    """

    mode: SandboxMode
    memory_limit: bool
    cpu_limit: bool
    signal_timeouts: bool
    process_groups: bool
    token_scan: bool
    job_objects: bool

    @property
    def process_cleanup(self) -> ProcessCleanup:
        """How the processes of a run are ended."""
        if self.process_groups:
            return "process-group-and-token-scan" if self.token_scan else "process-group"
        return "job-object" if self.job_objects else "taskkill"

    @property
    def warnings(self) -> tuple[str, ...]:
        """What this mode does not protect against that ``linux-rlimit`` does, one sentence
        each (empty for ``linux-rlimit``).  The text does not depend on the machine."""
        found: list[str] = []
        if not self.memory_limit:
            found.append(
                "no memory limit: code that allocates without bound is stopped only by the "
                "time limits"
            )
        if not self.cpu_limit:
            found.append("no CPU-time limit: only the wall-clock limits apply")
        if not self.signal_timeouts:
            found.append(
                "a call blocked in a system call (a sleep, a read) is not interrupted at its "
                "time limit; the watchdog ends the worker and the call counts as a time-out"
            )
        if self.process_groups and not self.token_scan:
            found.append(
                "processes that user code starts and that leave its process group (a new "
                "session, a double fork) are not ended"
            )
        elif not self.process_groups and not self.job_objects:
            found.append(
                "processes that user code starts are ended with the process tree, which "
                "misses those whose parent has already exited"
            )
        return tuple(found)


def current_features() -> PlatformFeatures:
    """Detect the mechanisms this process can use (cheap; no process is started)."""
    import signal

    try:
        import resource
    except ImportError:
        resource_limits = False
    else:
        resource_limits = hasattr(resource, "setrlimit") and hasattr(resource, "RLIMIT_CPU")
    linux = sys.platform.startswith("linux")
    return PlatformFeatures(
        platform=sys.platform,
        resource_limits=resource_limits,
        enforced_address_space_limit=linux and resource_limits,
        interval_timer=hasattr(signal, "setitimer") and hasattr(signal, "SIGALRM"),
        process_groups=hasattr(os, "killpg") and hasattr(os, "setsid"),
        token_scan=linux and os.path.isfile(f"/proc/{os.getpid()}/environ"),
        job_objects=_job_objects_available(),
    )


def strongest_mode(features: PlatformFeatures) -> SandboxMode:
    """The strongest sandbox mode the ``features`` allow."""
    posix = features.resource_limits and features.interval_timer and features.process_groups
    if posix and features.enforced_address_space_limit and features.token_scan:
        return "linux-rlimit"
    if posix:
        return "posix-basic"
    return "subprocess-timeout"


def sandbox_capabilities(
    requested: SandboxMode | None = None, features: PlatformFeatures | None = None
) -> SandboxCapabilities:
    """The mechanisms of the ``requested`` mode (the strongest available when ``None``).

    Raises:
        SandboxModeError: if ``requested`` is not a sandbox mode, or is stronger than the
            strongest mode of this platform.
    """
    features = features if features is not None else current_features()
    available = strongest_mode(features)
    mode = available if requested is None else requested
    if mode not in SANDBOX_MODES:
        raise SandboxModeError(
            f"unknown sandbox mode {mode!r}; expected one of {', '.join(SANDBOX_MODES)}"
        )
    if SANDBOX_MODES.index(mode) < SANDBOX_MODES.index(available):
        weaker = ", ".join(SANDBOX_MODES[SANDBOX_MODES.index(available) :])
        raise SandboxModeError(
            f"sandbox mode {mode} is not available on this platform ({features.platform}); "
            f"available: {weaker}"
        )
    return SandboxCapabilities(
        mode=mode,
        memory_limit=mode == "linux-rlimit",
        cpu_limit=mode != "subprocess-timeout",
        signal_timeouts=mode != "subprocess-timeout",
        process_groups=features.process_groups,
        token_scan=mode == "linux-rlimit",
        job_objects=features.job_objects and not features.process_groups,
    )


def _job_objects_available() -> bool:
    """Whether a Windows job object that ends its processes can be created here."""
    if sys.platform == "win32":
        from custodes.runtime import windows_job

        return windows_job.available()
    else:  # noqa: RET505 - both branches are platform-guarded, so mypy checks neither as dead
        return False
