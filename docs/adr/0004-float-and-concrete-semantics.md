# ADR 0004: `float` is Real in Z3 and Python `float` in concrete evaluation

## Context
SPECS.md maps `float` to `RealSort` and asks reports to mark the rounding abstraction. Dynamic modes
execute real Python code.

## Decision
The encoder uses exact real arithmetic (`RealVal(repr(literal))`). The evaluator uses native Python
semantics so that runtime checks and dynamic verdicts match what Python does. Every report on a spec
with `uses_real_abstraction` carries a `FLOAT_ABSTRACTION` INFO finding. When a symbolic witness is
replayed concretely and disagrees, a `WITNESS_REPLAY_MISMATCH` finding explains the difference
instead of hiding it.

## Consequences
Differential tests between encoder and evaluator compare floats only up to the abstraction (exact
comparison is restricted to int/bool/str/list domains).
