"""Exception hierarchy for Custodes.

Every error raised on purpose by Custodes derives from :class:`CustodesError`, so
callers (CLI, MCP server, benchmark runner) can catch one type and render a
structured message.  Each subclass carries the context a person needs to act.
"""

from __future__ import annotations


class CustodesError(Exception):
    """Base class for all Custodes errors."""


class UnsupportedExpressionError(CustodesError):
    """A spec expression or function-body expression uses syntax outside the grammar.

    Attributes:
        reason: Human-readable explanation of what is unsupported.
        source: The full expression text being parsed (if known).
        node_type: Python ``ast`` node class name that triggered the error.
        col_offset: 0-based column of the offending node within ``source``.
    """

    def __init__(
        self,
        reason: str,
        *,
        source: str | None = None,
        node_type: str | None = None,
        col_offset: int | None = None,
    ) -> None:
        self.reason = reason
        self.source = source
        self.node_type = node_type
        self.col_offset = col_offset
        where = f" (in `{source}`" + (f", column {col_offset}" if col_offset is not None else "")
        where = where + ")" if source is not None else ""
        super().__init__(f"{reason}{where}")


class SpecTypeError(UnsupportedExpressionError):
    """A spec expression is syntactically supported but ill-typed (e.g. ``"a" + 1``)."""


class SpecParseError(CustodesError):
    """A source file or spec text cannot be turned into SpecIR.

    Attributes:
        path: File the error refers to, if any.
        line: 1-based line number, if known.
    """

    def __init__(self, message: str, *, path: str | None = None, line: int | None = None) -> None:
        self.path = path
        self.line = line
        location = ""
        if path is not None:
            location = f"{path}:{line}: " if line is not None else f"{path}: "
        super().__init__(f"{location}{message}")


class SignatureMismatchError(CustodesError):
    """Two specs cannot be compared because their signatures are incompatible."""


class EvaluationError(CustodesError):
    """Concrete evaluation of a spec expression raised (division by zero, bad index, type error).

    Mirrors the Python exception the same expression would raise at runtime.
    """


class EvaluationLimitError(EvaluationError):
    """Concrete evaluation stopped at a resource limit (a quantifier range or budget).

    Unlike its base class this does not mirror a Python exception: the expression
    has a value, it is only too expensive to compute concretely.  The clause
    helpers in :mod:`custodes.ir.evaluator` propagate it instead of reporting a
    violation, and engines treat it as "unknown", never as a pass or a failure.
    """


class AdapterError(CustodesError):
    """No adapter can load the given path, or the adapter failed to read it."""


class ExecutionError(CustodesError):
    """The sandboxed execution worker failed as a whole (not a single call)."""


class SandboxModeError(CustodesError, ValueError):
    """A sandbox mode was requested that this platform cannot give (ADR 0024).

    A ``ValueError`` too, so that a configuration validator can report it as invalid input.
    """


class ChangeSetError(CustodesError):
    """The changed files of ``--changed-only`` or ``--base`` could not be determined (ADR 0025).

    Not inside a git work tree, an unknown ref, a repository without commits, no common
    ancestor, or git itself missing or failing; the message says which, and what to do.
    """


class BenchReportError(CustodesError):
    """The benchmark report (``custodes bench --report-md``) cannot be made or written.

    A ``SOURCE_DATE_EPOCH`` that is not a whole number of seconds, or a report path that
    cannot be written; the message says which.
    """


class OutputClosedError(CustodesError):
    """The CLI could not write its output: the reader of its stdout closed the pipe.

    The command line reports it as an ``error:`` line and exit code 2, never 1
    (which means "the gate failed"), whatever the verdict was.
    """


class OperationCancelled(BaseException):
    """The running audit was cancelled through its :class:`~custodes.cancellation.CancellationToken`.

    Deliberately *not* a :class:`CustodesError` (nor an :class:`Exception`):
    the engines turn the errors they expect into findings, and a cancellation
    must never become a finding, a verdict or a reward.  Like
    ``asyncio.CancelledError`` it passes through ``except Exception`` handlers
    and ends the whole operation.  Only callers that install a token
    (:func:`~custodes.cancellation.cancellation_scope`, e.g. the MCP server)
    ever see it.
    """


class LLMUnavailableError(CustodesError):
    """An LLM-backed command cannot get samples from the model.

    Raised for a missing optional ``[llm]`` extra or missing credentials, an
    unknown model-name prefix, and API failures that persist after the SDK's
    retries: a rejected key, no permission for or no such model, a bad request,
    rate limits, server errors and network errors.  The message says what to do.
    """
