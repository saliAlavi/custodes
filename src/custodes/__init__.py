"""Custodes: deterministic specification & intent-faithfulness verifier.

The top-level package exposes only the lightweight contract API, because user
modules import it at runtime and the sandbox worker must start fast.  It does
not import Z3, pydantic or the analysis engines; use :mod:`custodes.api` (or
the ``custodes`` CLI) for auditing.

Example:
    >>> from custodes import ensures, requires
    >>> @requires("x >= 0")
    ... @ensures("result >= x")
    ... def double(x: int) -> int:
    ...     return 2 * x
"""

from custodes.contracts import (
    ContractMetadata,
    ContractViolation,
    ensures,
    get_contracts,
    invariant,
    requires,
    spec_meta,
)

__version__ = "0.2.0"

__all__ = [
    "ContractMetadata",
    "ContractViolation",
    "__version__",
    "ensures",
    "get_contracts",
    "invariant",
    "requires",
    "spec_meta",
]
