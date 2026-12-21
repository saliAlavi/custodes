"""Shared pytest configuration: the ``fresh_process`` marker (ADR 0010 §1, ADR 0019).

Whether a quantified query comes back ``unknown`` (and therefore which search
path finds a witness) was observed to change with what ran earlier in the same
process.  The cause found was Z3 copying the definitions that SMT-LIB parsing
had left in its main context into every later query; parsing now runs in a
private context (ADR 0019).  A test that pins such a path, or that needs a main
context nothing has parsed in, still runs in a fresh interpreter:
``@pytest.mark.fresh_process`` runs the test body there.  The hook below starts
``python -m pytest <node id>`` in a new interpreter and passes or fails with it.
The test itself is unchanged, and so are its assertions.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

collect_ignore_glob = ["fixtures/*"]
"""Fixture projects (``tests/fixtures/audit_tests``) hold test files for ``custodes
audit-tests`` to read; they are not tests of Custodes."""

_IN_FRESH_PROCESS = "CUSTODES_TEST_IN_FRESH_PROCESS"
"""Set in the child interpreter, where the marked test runs normally."""

_FRESH_PROCESS_TIMEOUT_S = 900
"""Wall-clock limit for one test's child interpreter (the host may be heavily loaded)."""


def pytest_configure(config: pytest.Config) -> None:
    """Register the ``fresh_process`` marker (``--strict-markers`` is on)."""
    config.addinivalue_line(
        "markers",
        "fresh_process: run the test in a fresh Python interpreter (it pins Z3 behaviour that "
        "earlier work in the same process could change, ADR 0010 and ADR 0019)",
    )


@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem: pytest.Function) -> bool | None:
    """Run a ``fresh_process`` test in a child interpreter; other tests run as usual."""
    if pyfuncitem.get_closest_marker("fresh_process") is None or os.environ.get(_IN_FRESH_PROCESS):
        return None
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", pyfuncitem.nodeid],
        cwd=pyfuncitem.config.rootpath,
        env={**os.environ, _IN_FRESH_PROCESS: "1"},
        capture_output=True,
        text=True,
        check=False,
        timeout=_FRESH_PROCESS_TIMEOUT_S,
    )
    if completed.returncode != 0:
        output = (completed.stdout + completed.stderr).strip()
        pytest.fail(
            f"{pyfuncitem.nodeid} failed in a fresh interpreter "
            f"(exit code {completed.returncode}):\n{output[-6000:]}",
            pytrace=False,
        )
    return True
