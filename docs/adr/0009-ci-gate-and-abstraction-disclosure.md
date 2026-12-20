# ADR 0009: The CI gate fails on undecided hard-gate checks; string abstraction is disclosed

## Context
SPECS.md §8.1 defines the `specaudit audit` exit code: 0 "if no CRITICAL findings, impl verified,
and MKS >= --min-mks". The first `AuditReport.passed` implemented exactly that. The Phase 2 review
found two gaps:

1. **UNKNOWN passed the gate.** When Z3 cannot decide an Engine 1 hard-gate check (vacuous
   precondition, unsatisfiable spec, tautological postcondition), Engine 1 emits a `SOLVER_UNKNOWN`
   WARNING. A WARNING is not CRITICAL, so a spec whose every gate check was undecided passed CI.
   That contradicts the project rule "UNKNOWN is never reported as a pass" (SPECS.md §2, CLAUDE.md)
   and treats an undecided spec more leniently than an undecided implementation (an implementation
   whose verification is UNKNOWN is "not verified" and already fails).
2. **The string alphabet was silent.** Z3 strings hold characters up to U+2FFFF (ADR 0008 §5);
   Python strings go up to U+10FFFF. Engine 4 proved
   `@requires("len(s) == 1") @ensures("result") def f(s: str) -> bool: return s <= "\U0002FFFF"`
   with no finding, yet `f("\U00030000")` is `False`. Floats have the same kind of gap and are
   disclosed with a `FLOAT_ABSTRACTION` INFO finding; strings had nothing.

## Decision
1. `AuditReport.failure_reasons` lists every reason the gate fails, one sentence each:
   a CRITICAL finding; a hard-gate check (`reporting.models.HARD_GATE_CHECKS`, the names Engine 1
   uses in `VacuityReport.checks`) that ended `UNKNOWN` (`VacuityReport.gate_undecided`); an
   implementation that is not verified (`NOT_APPLICABLE` is exempt); MKS below `min_mks`.
   `AuditReport.passed` is `not failure_reasons`. The CLI prints the reasons, and the JSON/MCP
   output includes them. Undecided checks outside the hard gate (redundancy, underspecified output,
   partial clauses) do not fail the gate: they only refine the report.
2. New `FindingKind.STRING_ABSTRACTION` (INFO). Engine 1 emits it when `SpecIR.uses_string_abstraction`
   is true (a parameter, the result or a clause involves `str`). Engine 4 emits it with a symbolic
   verdict when the spec or the translated body involves `str` (a String, or sequence of String,
   sub-term). It follows `FLOAT_ABSTRACTION` and comes before the other findings.

## Alternatives
* Keep the literal §8.1 reading and leave the SOLVER_UNKNOWN WARNING as the only signal: rejected,
  because CI only sees the exit code and would report an undecided spec as passing.
* Make SOLVER_UNKNOWN on a gate check CRITICAL: rejected, because CRITICAL means "a defect was
  found", and the bench's hard validity gate (SPECS.md §7) must not zero a reward on the strength of
  a solver timeout as if a trap had been caught. The gate failure is reported as its own reason.
* Model the full Unicode range in Z3: not possible with Z3 5.5.0's string theory.

## Consequences
* A spec whose gate checks time out fails `specaudit audit` with a reason that says so; raising
  `--timeout-ms` (or simplifying the spec) is the remedy. This deviates from the literal text of
  SPECS.md §8.1 in the direction of the hard rule in SPECS.md §2.
* Reports about `str` specs carry one more INFO finding.
