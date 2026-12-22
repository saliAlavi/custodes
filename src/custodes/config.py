"""Validated configuration shared by every engine.

The configuration is built once at an entry point (CLI, MCP server, benchmark
runner or a library caller) and passed down explicitly; no module reads global
settings on its own.
"""

from __future__ import annotations

from typing import Final

from pydantic import BaseModel, ConfigDict, Field, field_validator

from custodes.ir.module_scope import ContractLibrary
from custodes.runtime.capabilities import SandboxMode

MAX_TIMEOUT_MS: Final = 2**32 - 1
"""Largest ``timeout_ms``: Z3's ``timeout`` parameter is an unsigned 32-bit integer, so a
larger value would silently wrap around (``2**32 + 1`` ms would become 1 ms)."""

MAX_SEED: Final = 2**32 - 1
"""Largest ``random_seed``: Z3's ``random_seed`` is an unsigned 32-bit integer (it ignores,
with a warning on stderr, a negative or larger seed)."""

MAX_EXEC_TIMEOUT_S: Final = 365 * 24 * 3600.0
"""Largest ``exec_timeout_s`` and ``exec_total_timeout_s``: one year (31,536,000 s), in effect
no limit.  Both must be finite: the sandbox worker's timers (``setitimer``, the
``faulthandler`` watchdog at 1.25 times a limit) and ``RLIMIT_CPU`` overflow at about
7e9 s, and an infinite value cannot be rounded to the CPU limit at all."""

MIN_EXEC_MEMORY_MB: Final = 64
"""Smallest ``exec_memory_mb`` the configuration accepts (under most locales the worker itself
needs far more, see :attr:`AuditConfig.exec_memory_mb`)."""

MAX_EXEC_MEMORY_MB: Final = 2**43 - 1
"""Largest ``exec_memory_mb`` (about 8 EiB, in effect no limit): the largest number of MiB
whose byte count still fits the signed 64-bit value ``setrlimit(RLIMIT_AS)`` accepts."""


class AuditConfig(BaseModel):
    """Tunable parameters for all four engines.

    Attributes:
        timeout_ms: Per-query Z3 timeout in milliseconds (1 to :data:`MAX_TIMEOUT_MS`).
            A query that times out yields ``SolverStatus.UNKNOWN`` and is never
            reported as a pass.
        random_seed: Seed pinned into Z3 and every other random source (0 to
            :data:`MAX_SEED`).
        max_mutants: Upper bound on mutants evaluated per function (Engine 2).
        dynamic_samples: Number of valid inputs sampled in dynamic mode (Engines 2 & 4).
        min_mks: Mutation Kill Score threshold below which ``WEAK_SPEC`` is emitted.
        exec_timeout_s: Wall-clock limit for one sandboxed function call, in seconds
            (finite, above 0, at most :data:`MAX_EXEC_TIMEOUT_S`).
        exec_total_timeout_s: Wall-clock limit for one sandbox worker process, in
            seconds (finite, above 0, at most :data:`MAX_EXEC_TIMEOUT_S`).
        exec_memory_mb: Address-space limit (``RLIMIT_AS``) for the sandbox worker
            process, in MiB (:data:`MIN_EXEC_MEMORY_MB` to
            :data:`MAX_EXEC_MEMORY_MB`); this is mapped memory, not resident
            memory.  How much the bare worker already maps depends on the locale:
            under one that glibc loads from its locale archive (on RHEL 9, for
            example, ``en_US.UTF-8`` and ``C.UTF-8``) it maps about 250 MB, the
            archive alone about 210 MB; under ``LANG=C`` it runs in about 35 MB.
            Values below the worker's own use make the executor raise
            ``ExecutionError`` at start, and values just above it leave user code
            almost nothing.
        default_int_bound: Magnitude bound used for integer *sampling* when a
            parameter has no ``domain_bounds`` (does not restrict SMT queries).
        quantifier_bound: When an unbounded Z3 query over quantified clauses is
            ``unknown``, the engines retry it with every quantifier range limited
            to at most this many indices and the quantifiers expanded exactly
            (ADR 0007).  A model found that way is a genuine witness; "no model
            within the bound" is never reported as a proof.
        minimize_witnesses: Ask Z3 for small-magnitude witnesses (more readable).
        replay_witnesses: Re-execute symbolic witnesses concretely to cross-check them.
        sandbox_mode: The isolation of the code the engines run (ADR 0024): ``None`` for
            the strongest this platform has (``linux-rlimit`` on Linux, ``posix-basic``
            on macOS, ``subprocess-timeout`` on Windows), or a weaker one.  A stronger
            one than the platform has makes the executor raise ``SandboxModeError``.
            ``exec_memory_mb`` applies only in ``linux-rlimit`` mode.
        contract_libraries: Python contract libraries whose decorators are read as
            contracts too, besides Custodes' own (``"icontract"``, ``"deal"``; ADR
            0026).  Stored sorted and without repeats.  Empty: only Custodes'.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    timeout_ms: int = Field(default=5000, ge=1, le=MAX_TIMEOUT_MS)
    random_seed: int = Field(default=42, ge=0, le=MAX_SEED)
    max_mutants: int = Field(default=50, ge=0)
    dynamic_samples: int = Field(default=200, ge=1)
    min_mks: float = Field(default=0.85, ge=0.0, le=1.0)
    exec_timeout_s: float = Field(default=2.0, gt=0.0, le=MAX_EXEC_TIMEOUT_S, allow_inf_nan=False)
    exec_total_timeout_s: float = Field(
        default=120.0, gt=0.0, le=MAX_EXEC_TIMEOUT_S, allow_inf_nan=False
    )
    exec_memory_mb: int = Field(default=2048, ge=MIN_EXEC_MEMORY_MB, le=MAX_EXEC_MEMORY_MB)
    default_int_bound: int = Field(default=1000, ge=1)
    quantifier_bound: int = Field(default=8, ge=1, le=64)
    minimize_witnesses: bool = True
    replay_witnesses: bool = True
    sandbox_mode: SandboxMode | None = None
    contract_libraries: tuple[ContractLibrary, ...] = ()

    @field_validator("contract_libraries")
    @classmethod
    def _sorted_libraries(cls, value: tuple[ContractLibrary, ...]) -> tuple[ContractLibrary, ...]:
        """Sort and deduplicate, so equal settings give equal configs and reports."""
        return tuple(sorted(set(value)))


DEFAULT_CONFIG = AuditConfig()
