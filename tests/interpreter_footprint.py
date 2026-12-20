"""How much address space a bare Python interpreter maps on this platform.

The sandbox's memory limit (``exec_memory_mb``, applied as ``RLIMIT_AS``) stops the worker only
when it is below the address space the worker already uses, and that amount depends on the
platform and on the locale. On the development machines (RHEL 9, glibc 2.34) a bare
interpreter maps about 240 MB under ``LANG=en_US.UTF-8``, 213 MB of it glibc's locale archive,
and about 26 MB under ``LANG=C``; on GitHub's Ubuntu runners the worker fits in 64 MB as well.
Tests that need 64 MB to be too little for the worker measure first and skip where it is not.

The worker inherits the test process's environment, so a fresh interpreter started here sees
the same locale as the worker will.
"""

from __future__ import annotations

import subprocess
import sys

_MEASURE = (
    "import os\n"
    "try:\n"
    "    pages = int(open('/proc/self/statm').read().split()[0])\n"
    "except OSError:\n"
    "    print('none')\n"
    "else:\n"
    "    print(pages * os.sysconf('SC_PAGE_SIZE') / 2**20)\n"
)


def fresh_interpreter_address_space_mb() -> float | None:
    """The address space, in MiB, of a fresh ``sys.executable`` process right after start-up.

    Returns:
        The size, or ``None`` on a platform without ``/proc/self/statm``.
    """
    out = subprocess.run(
        [sys.executable, "-c", _MEASURE], capture_output=True, text=True, check=True, timeout=60
    ).stdout.strip()
    return None if out == "none" else float(out)


def interpreter_fits_in(memory_mb: int) -> bool:
    """Whether a bare interpreter of this platform fits in ``memory_mb`` MiB of address space.

    ``True`` also when the size cannot be measured, so that a test which needs the limit to be
    too small skips rather than fails for the wrong reason.
    """
    in_use = fresh_interpreter_address_space_mb()
    return in_use is None or in_use <= memory_mb
