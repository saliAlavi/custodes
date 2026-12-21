"""The execution ports: run user functions on concrete inputs (ARCHITECTURE.md §4.5), and
run a user's test suite (:class:`SuiteRunner`, ADR 0022 §6).

Engines that need concrete behaviour (dynamic mutation analysis, dynamic
verification, witness replay) depend only on the :class:`FunctionExecutor`
protocol defined here; the composition roots (``api.py``, ``bench/`` and tests)
pass in a concrete implementation such as
:class:`custodes.runtime.sandbox.SubprocessExecutor`.

Outcome convention (ARCHITECTURE.md §3.4): ``status="ok"`` means the call
returned normally and ``value`` holds the JSON form of the returned value;
``status="error"`` (an exception, an unserialisable return value, a module that
failed to import, a worker that crashed during this call) and
``status="timeout"`` (the per-call time limit) both mean the call did not
return normally (``¬R``), with a human-readable reason in ``error``.

One exception: an outcome whose ``error`` starts with :data:`NOT_RUN_PREFIX`
(status ``"error"``, see :func:`is_not_run`) is an input the executor did *not*
run to completion for reasons that are not the call's fault (the worker's
wall-clock budget ran out, or the worker died too often on earlier inputs).
It says nothing about the function and must be neither a failure nor a pass.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, JsonValue

ExecStatus = Literal["ok", "error", "timeout"]
"""How one call ended: returned normally, failed, or exceeded its time limit."""

NOT_RUN_PREFIX = "not run: "
"""Start of the ``error`` of an input that was not run to completion (see :func:`is_not_run`)."""


class ExecutionJob(BaseModel):
    """One function of one module, to be called once per input.

    Attributes:
        module_source: Full source text of the module that defines the function
            (already decoded: an encoding declaration in it is ignored, as by
            ``compile()``).  The module is imported as ``__custodes_target__``
            (so an ``if __name__ == "__main__":`` block does not run) and stays
            registered in ``sys.modules`` under that name while the job's calls
            run.
        function_name: Name of the module-level function to call.
        inputs: One keyword-argument mapping per call, in call order.  Values are
            JSON values; lists arrive as fresh Python lists in every call.
        module_path: File the module came from, if any.  Its directory is the
            working directory during the job.  Outside a package that directory
            is also put first on ``sys.path`` (so sibling modules import, as for
            ``python path/to/module.py``); inside a package (directories with an
            ``__init__.py`` and an identifier name) the package root is, followed
            by the module's own directory (so bare sibling imports still work),
            and the module imports as ``python -m pkg.mod`` run from the root
            would import it (``__package__`` set, relative imports work).  Without
            a path a
            private temporary directory is used.
        max_timeouts: If set, once this many calls of the job have exceeded the
            per-call time limit (timeouts and stalls), the job's remaining inputs
            are not run: their outcomes are *not run* (:func:`is_not_run`).  A
            function that never terminates then costs a few time limits instead
            of one per input.  ``None`` (the default) runs every input.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    module_source: str
    function_name: str = Field(min_length=1)
    inputs: list[dict[str, JsonValue]]
    module_path: str | None = None
    max_timeouts: int | None = Field(default=None, ge=1)


class ExecOutcome(BaseModel):
    """The result of one call of one job.

    Attributes:
        status: ``"ok"`` (returned normally), ``"error"`` (did not return
            normally, see ``error``) or ``"timeout"`` (exceeded the per-call limit).
        value: The returned value when ``status == "ok"`` (``None``, ``bool``,
            ``int``, ``float`` -- including ``inf``/``nan`` --, ``str`` or a list
            of these); ``None`` otherwise.
        error: Why the call did not return normally (``"ExcType: message"``,
            ``"unserialisable return type tuple"``, ``"worker crashed: signal 11
            (SIGSEGV)"``, ...); ``None`` when ``status == "ok"``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: ExecStatus
    value: JsonValue = None
    error: str | None = None


@runtime_checkable
class FunctionExecutor(Protocol):
    """Port through which engines execute user code concretely."""

    def run(self, jobs: Sequence[ExecutionJob]) -> list[list[ExecOutcome]]:
        """Run every job and return one outcome per input, in job and input order.

        Failures of user code (exceptions, timeouts, crashes, memory exhaustion)
        are reported as outcomes, never raised.

        Raises:
            custodes.errors.ExecutionError: if the execution machinery itself
                cannot run at all.
        """
        ...


def is_not_run(outcome: ExecOutcome) -> bool:
    """Whether ``outcome`` stands for an input the executor did not run to completion.

    Such an outcome (``status="error"``, ``error`` starting with
    :data:`NOT_RUN_PREFIX`) is no evidence about the function either way.
    """
    return outcome.status == "error" and (outcome.error or "").startswith(NOT_RUN_PREFIX)


# ---------------------------------------------------------------------------
# Running a user's test suite (custodes audit-tests, ADR 0022 §6)
# ---------------------------------------------------------------------------

SuiteStatus = Literal["passed", "failed", "no_tests", "timeout", "error"]
"""How one run of a test suite ended.

``passed``: every collected test passed (or was skipped); ``failed``: a test failed or
errored (pytest exit status 1, with no collection error); ``no_tests``: nothing was
collected; ``timeout``: the run exceeded its time limit and was killed, or pytest-timeout (a
project's ``timeout`` setting) stopped a test; ``error``: anything
else (a collection error -- also when pytest goes on after it -- a usage error, an internal
error, a crash, a missing pytest).
"""


class ServedModule(BaseModel):
    """A target file whose imports the run watches, and the text it runs (ADR 0022 §6).

    The run never invents an import: a module is served only when the test process's own
    import system resolves its name to this file (under whatever name: ``shop.pricing``,
    ``src.shop.pricing``), and then it runs :attr:`source` in place of the file's text.

    Attributes:
        path: The file (absolute); it stays the module's ``__file__``.
        source: Text to run in place of the file's own (a mutant), or ``None`` for the file
            as it is.  The file itself is never changed.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    source: str | None = None


class SuiteRunJob(BaseModel):
    """One run of some test files.

    Attributes:
        test_files: The test files to run (absolute paths).
        cwd: The working directory (the project root); it is also first on ``sys.path``,
            as for ``python -m pytest``.
        served: The target files whose imports the run watches (and serves, for a mutant).
        timeout_s: Wall-clock limit of the run; the run is killed after it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    test_files: list[str] = Field(min_length=1)
    cwd: str
    served: list[ServedModule] = Field(default_factory=list)
    timeout_s: float = Field(gt=0)


class SuiteRunOutcome(BaseModel):
    """How one :class:`SuiteRunJob` ended.

    Attributes:
        status: See :data:`SuiteStatus`.
        exit_code: pytest's exit status (``None`` when the run's time limit ended it;
            negative: the signal that ended the process).
        failed: Node ids of the tests that failed or errored, in the order they ran.
        passed: How many tests passed.
        skipped: How many tests were skipped (including expected failures).
        imported: The paths of :attr:`SuiteRunJob.served` files that the run imported.
        unserved: Served path -> loader class, for mutants the run could not run: the tests
            imported the file through a loader that cannot run given text, so the original
            code ran in its place.
        detail: Why the run ended as it did, for ``timeout`` and ``error`` (the end of the
            output, a collection error, ...).
        duration_s: Wall-clock time of the run (to size later time limits; not reported).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: SuiteStatus
    exit_code: int | None = None
    failed: list[str] = Field(default_factory=list)
    passed: int = 0
    skipped: int = 0
    imported: list[str] = Field(default_factory=list)
    unserved: dict[str, str] = Field(default_factory=dict)
    detail: str | None = None
    duration_s: float = 0.0


@runtime_checkable
class SuiteRunner(Protocol):
    """Port through which ``custodes audit-tests`` runs the user's tests.

    Attributes:
        python: The interpreter that runs the tests (shown in the report).
    """

    python: str

    def run(self, jobs: Sequence[SuiteRunJob]) -> list[SuiteRunOutcome]:
        """Run every job and return one outcome per job, in job order.

        A run that fails, times out or crashes is an outcome, never an exception.

        Raises:
            custodes.errors.ExecutionError: if no run can be started at all (no interpreter).
        """
        ...
