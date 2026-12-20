"""Sandboxed execution of user functions (ARCHITECTURE.md §4.5, ADR 0005).

* :mod:`custodes.runtime.base` -- the :class:`FunctionExecutor` port and the
  :class:`ExecutionJob` / :class:`ExecOutcome` models.
* :mod:`custodes.runtime.sandbox` -- :class:`SubprocessExecutor`, which runs
  jobs in a resource-limited worker process.
* :mod:`custodes.runtime.worker` -- the worker process entry point.

The names above are exported lazily: the worker process imports this package
too, and must not pay for (or be affected by) pydantic.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from custodes.runtime.base import ExecOutcome, ExecutionJob, FunctionExecutor
    from custodes.runtime.sandbox import SubprocessExecutor

__all__ = ["ExecOutcome", "ExecutionJob", "FunctionExecutor", "SubprocessExecutor"]

_EXPORTS = {
    "ExecOutcome": "custodes.runtime.base",
    "ExecutionJob": "custodes.runtime.base",
    "FunctionExecutor": "custodes.runtime.base",
    "SubprocessExecutor": "custodes.runtime.sandbox",
}


def __getattr__(name: str) -> Any:
    """Import an exported name on first access (PEP 562)."""
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module(module_name), name)
