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
import time  # noqa: E402
from ctypes import wintypes  # noqa: E402
from typing import Any  # noqa: E402

__all__ = ["Job", "available"]

_ERROR_MORE_DATA = 234
_JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION_CLASS = 1
_JOB_OBJECT_BASIC_PROCESS_ID_LIST_CLASS = 3
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
_JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x0400
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001
_SYNCHRONIZE = 0x0010_0000
_TERMINATED_EXIT_CODE = 1
_WAIT_OBJECT_0 = 0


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


class _BasicAccountingInformation(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_int64),
        ("TotalKernelTime", ctypes.c_int64),
        ("ThisPeriodTotalUserTime", ctypes.c_int64),
        ("ThisPeriodTotalKernelTime", ctypes.c_int64),
        ("TotalPageFaultCount", wintypes.DWORD),
        ("TotalProcesses", wintypes.DWORD),
        ("ActiveProcesses", wintypes.DWORD),
        ("TotalTerminatedProcesses", wintypes.DWORD),
    ]


_EMPTY_POLL_S = 0.01
"""How often :meth:`Job.wait_until_empty` asks whether the job's processes have ended."""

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
_kernel32.QueryInformationJobObject.argtypes = (
    wintypes.HANDLE,
    ctypes.c_int,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
)
_kernel32.QueryInformationJobObject.restype = wintypes.BOOL
_kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
_kernel32.WaitForSingleObject.restype = wintypes.DWORD
_kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
_kernel32.CloseHandle.restype = wintypes.BOOL


def _process_id_list(capacity: int) -> ctypes.Structure:
    """An empty ``JOBOBJECT_BASIC_PROCESS_ID_LIST`` with room for ``capacity`` ids."""

    class ProcessIdList(ctypes.Structure):
        _fields_ = [
            ("NumberOfAssignedProcesses", wintypes.DWORD),
            ("NumberOfProcessIdsInList", wintypes.DWORD),
            ("ProcessIdList", ctypes.c_size_t * capacity),
        ]

    return ProcessIdList()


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
        self._ending: list[int] = []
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
        """End every process in the job (no error if they have all exited).

        A handle to each of them is kept first, so that :meth:`wait_until_empty` can wait
        for the processes themselves.
        """
        if self._handle is not None:
            self._ending += self._open_processes()
            _kernel32.TerminateJobObject(self._handle, _TERMINATED_EXIT_CODE)

    def _open_processes(self) -> list[int]:
        """A handle to wait on for each process now in the job (none if it cannot be queried)."""
        capacity = 64
        while True:
            ids: Any = _process_id_list(capacity)
            if _kernel32.QueryInformationJobObject(
                self._handle,
                _JOB_OBJECT_BASIC_PROCESS_ID_LIST_CLASS,
                ctypes.byref(ids),
                ctypes.sizeof(ids),
                None,
            ):
                break
            if ctypes.get_last_error() != _ERROR_MORE_DATA:
                return []
            capacity *= 2
        pids = ids.ProcessIdList[: ids.NumberOfProcessIdsInList]
        handles = (_kernel32.OpenProcess(_SYNCHRONIZE, False, pid) for pid in pids)
        return [handle for handle in handles if handle]

    def active_processes(self) -> int:
        """How many processes of the job are still running (0 once the job is closed).

        Raises:
            OSError: if the job cannot be queried.
        """
        if self._handle is None:
            return 0
        info = _BasicAccountingInformation()
        if not _kernel32.QueryInformationJobObject(
            self._handle,
            _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
            None,
        ):
            raise _failure("QueryInformationJobObject")
        return int(info.ActiveProcesses)

    def wait_until_empty(self, timeout: float) -> bool:
        """Wait at most ``timeout`` seconds until the job's processes have ended; return
        whether that happened (``False`` also if the job cannot be queried).

        :meth:`terminate` only starts ending the processes.  Until they have ended, the
        files they hold open, such as the output log that a run's processes inherit,
        cannot be deleted on Windows.  The job's count of active processes can reach 0
        while an exiting process still has its files open; the process object is signalled
        only after they are closed.  So the processes that :meth:`terminate` ended are
        waited for first, and the count then covers any that started in between.
        """
        deadline = time.monotonic() + timeout
        for handle in self._ending:
            remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
            if _kernel32.WaitForSingleObject(handle, remaining_ms) != _WAIT_OBJECT_0:
                return False
        while True:
            try:
                if self.active_processes() == 0:
                    return True
            except OSError:
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(_EMPTY_POLL_S, remaining))

    def close(self) -> None:
        """Close the job; the system ends the processes still in it."""
        ending, self._ending = self._ending, []
        for process in ending:
            _kernel32.CloseHandle(process)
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
