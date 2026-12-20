# ADR 0002: Partial operations: "an evaluation error is a violation"

## Context
Z3 treats `x / 0` and out-of-range `seq.nth` as unconstrained values, whereas Python raises.
Encoding them naively would let a spec "hold" or "fail" on inputs where Python cannot evaluate it,
and would make symbolic and dynamic verdicts disagree.

## Decision
The encoder returns `(value, defined)` for every expression, following Python's short-circuit
evaluation order (ARCHITECTURE.md §3.2). A clause holds iff `defined ∧ value`. A function returns
normally iff its translation's `returns` condition holds. `implies(a, b)` is short-circuit.
Engine 1 adds a sixth check, `PARTIAL_CLAUSE` (WARNING), reporting clauses that can raise on
valid inputs.

## Alternatives
* Treat undefined as "true" (vacuous): hides bugs in specs.
* Reject specs with partial operators: too restrictive (`a // b` with `requires b != 0` is common).

## Consequences
The concrete evaluator and the encoder must agree on definedness; a differential property test
checks that they do.
