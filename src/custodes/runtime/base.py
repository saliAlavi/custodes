"""The execution port: run user functions on concrete inputs (ARCHITECTURE.md §4.5).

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
