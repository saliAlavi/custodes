# ADR 0008: Refinements found while testing the IR (pow, depth limits, resource limits, ranges)

## Context
Differential testing (evaluator vs. encoder vs. real Python) and an adversarial review of Phase 1
found places where the first IR design disagreed with Python or crashed on valid input.

## Decision
1. **`pow` IR node.** `a ** k` (k an int literal 0..16) is a `BinOp(op="pow")`. The evaluator uses
   Python's `**`, so float rounding and `OverflowError` match Python exactly. The encoder still uses
   the exact product. Desugaring to repeated `mul` (the first design) rounded differently from
   Python and dropped the base's definedness for `k = 0`.
2. **Depth limits.** The parser rejects expressions nested deeper than 64 levels, so acceptance does
   not depend on the caller's stack depth and every accepted `SpecIR` round-trips through JSON. The
   translator reports statement nesting deeper than 100 levels as not symbolic.
3. **Resource limits are not violations.** The evaluator raises `EvaluationLimitError` (in
   `errors.py`) when a quantifier exceeds `MAX_QUANTIFIER_RANGE` indices or nested quantifiers
   exceed their shared budget. The clause helpers propagate it: the value is unknown.
4. **Float range is part of the Real abstraction** (extends ADR 0004; ADR 0004 itself is unchanged).
   Overflow to `inf` / `OverflowError`, including `float(n)` for huge ints, is not modelled by Z3
   reals. Such clauses contain a REAL node, so `FLOAT_ABSTRACTION` is already reported.
5. **Z3's string alphabet ends at U+2FFFF.** Literals with larger characters are rejected as
   unsupported instead of being silently mis-encoded.
6. **Builtins and decorators are resolved per module.** A builtin rebound at module level, or a
   decorator that is not SpecAudit's, makes a function non-symbolic (`ir/module_scope.py`).

## Alternatives
* Model float overflow in Z3 (FP theory): far slower and contrary to SPECS.md's Real mapping.
* Raise the recursion limit instead of a depth limit: acceptance would still depend on the stack.

## Consequences
The evaluator and the encoder agree on value and definedness for every int/bool/str/list
expression (property-tested), and on floats up to the documented abstraction.
