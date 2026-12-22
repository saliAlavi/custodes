"""Windows job objects: end a run together with every process it started (ADR 0024).

Windows has no process groups that a parent can kill as a whole, and a process whose
parent has exited is not re-parented, so ``taskkill /T`` cannot find it any more.  A
*job object* holds a process and, by default, every process it creates; terminating the
job ends them all, and with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` the system ends them
too when the last handle to the job closes -- also when Custodes itself is killed.
``JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION`` keeps a crashing process from waiting
in a Windows Error Reporting dialog until its time limit.

A process is placed in its job right after it is created.  The window before that is
far shorter than the interpreter's start-up, before which the worker runs no user code.

Imported only on Windows (:func:`custodes.runtime.capabilities.current_features`,
:mod:`custodes.runtime.processes`).
"""

from __future__ import annotations

import sys

assert sys.platform == "win32", "custodes.runtime.windows_job is imported only on Windows"

import ctypes  # noqa: E402 - after the platform check, which tells mypy the platform
from ctypes import wintypes  # noqa: E402

__all__ = ["Job", "available"]

_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
_JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x0400
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001
_TERMINATED_EXIT_CODE = 1


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _BasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _ExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimitInformation),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
_kernel32.CreateJobObjectW.restype = wintypes.HANDLE
_kernel32.SetInformationJobObject.argtypes = (
    wintypes.HANDLE,
    ctypes.c_int,
    ctypes.c_void_p,
    wintypes.DWORD,
)
_kernel32.SetInformationJobObject.restype = wintypes.BOOL
_kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
_kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
_kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
_kernel32.TerminateJobObject.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
_kernel32.CloseHandle.restype = wintypes.BOOL


def _failure(what: str) -> OSError:
    code = ctypes.get_last_error()
    return OSError(code, f"{what} failed: {ctypes.FormatError(code).strip()}")


class Job:
    """A job object that ends its processes when it is terminated or closed."""

    def __init__(self) -> None:
        """Create the job.

        Raises:
            OSError: if the job cannot be created or configured.
        """
        handle = _kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise _failure("CreateJobObjectW")
        self._handle: int | None = handle
        info = _ExtendedLimitInformation()
        info.BasicLimitInformation.LimitFlags = (
            _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | _JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION
        )
        if not _kernel32.SetInformationJobObject(
            handle,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            error = _failure("SetInformationJobObject")
            self.close()
            raise error

    def assign(self, pid: int) -> None:
        """Place process ``pid`` (and the processes it will create) in the job.

        Raises:
            OSError: if the process cannot be opened or assigned.
        """
        process = _kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
        if not process:
            raise _failure("OpenProcess")
        try:
            if not _kernel32.AssignProcessToJobObject(self._handle, process):
                raise _failure("AssignProcessToJobObject")
        finally:
            _kernel32.CloseHandle(process)

    def terminate(self) -> None:
        """End every process in the job (no error if they have all exited)."""
        if self._handle is not None:
            _kernel32.TerminateJobObject(self._handle, _TERMINATED_EXIT_CODE)

    def close(self) -> None:
        """Close the job; the system ends the processes still in it."""
        handle, self._handle = self._handle, None
        if handle is not None:
            _kernel32.CloseHandle(handle)


def available() -> bool:
    """Whether a job object with the limits above can be created here."""
    try:
        Job().close()
    except OSError:
        return False
    return True
