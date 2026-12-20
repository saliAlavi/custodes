# ADR 0010: Refinements found while building Engines 1 and 4, sampling, the sandbox and SMT-LIB

## Context
Building Phase 2 (bounded witness search, Engine 1, input sampling, the sandbox, the SMT-LIB2
adapter and Engine 4) and an adversarial review of it (15 confirmed findings, 6 critical) showed
where the designs in ADR 0005 and ADR 0007 were incomplete. ADRs 0005 and 0007 stay as accepted;
this ADR amends them where stated.

## Decision
1. **Z3 history dependence is reduced, not removed (amends ADR 0007).** A fresh `z3.Context` per
   query does not isolate all of Z3 5.5.0's state. Whether a quantified query comes back `unknown`,
   and which genuine witness a sequence query returns, can still depend on earlier queries in the
   same process. Reports are identical across fresh processes. Soundness is unaffected, because
   every SAT is a genuine model and UNSAT comes only from the unbounded query. Tests that pin the
   bounded-retry path run in a fresh interpreter, and no engine may depend on which search path
   produced a witness.
2. **Bounded expansion is capped (amends ADR 0007).** A nest of `k` quantifiers expands each level
   into `b = max(1, min(B, ⌊4096^(1/k)⌋))` instances, and `exact` uses the same `b`. Without the cap
   `B**k` body instances were built in Python, outside any solver timeout.
3. **Bounded-only mode (amends ADR 0007).** Once one of an engine's searches needed the bounded
   retry, the engine may build later queries in bounded mode for both attempts. Sampling does this
   for an all-distinct precondition: 30 samples went from 50.6 s to 5.5 s. Models stay genuine, and
   an UNSAT from such a query is never used as a proof or as "all inputs found".
4. **Partial queries use partial exactness.** A query over only some clauses (precondition
   satisfiability, Engine 4's query 1, partial-clause checks) conjoins the `exact` of exactly the
   encodings it uses, not `side_condition(r)` for the whole spec.
5. **Sandbox failures are charged per input (amends ADR 0005).**
   - A crash during a call is an error on that input only; a stall (the faulthandler watchdog,
     armed at 1.25x and kept below 1.5x of the phase allowance) is a timeout on that input.
   - A crash or stall while loading the module is `import failed` for every input.
   - Inputs not run because the worker's wall clock ran out, or because the worker died
     `MAX_WORKER_DEATHS_PER_JOB = 3` times, get an error starting with `"not run: "`
     (`runtime.base.is_not_run`). Engines treat them as neither violation nor evidence.
   - The first job of a dead worker is not run again, because it already ran alone.

   Before this change, one slow or crashing input turned a correct function into `VIOLATED`.
6. **Escaped processes are cleaned up.** Each worker carries a random `SPECAUDIT_SANDBOX_TOKEN`.
   After it ends, the parent kills this user's processes whose environment carries the token. This
   covers children that `setsid` out of the process group. It is Linux-only and best effort, and the
   sandbox is still not a security boundary (ADR 0005).
7. **SMT-LIB2 `push`/`pop` scope assertions** (per block; metadata is not scoped). Ignoring `pop`
   made retracted assertions part of the spec and produced false `VACUOUS_PRECONDITION` findings.
   Helpers are macro-expanded with capture-avoiding substitution under step and size budgets,
   because Z3's own `define-fun` expansion is exponential in nesting depth.
8. **Oversized integers** (beyond `sys.get_int_max_str_digits()`) are rejected at parse time
   (`UnsupportedExpressionError` / `SpecParseError`), and minimisation stops when the objective's
   denominator exceeds 64 bits. They used to escape as a bare `ValueError`.

## Alternatives
* Run every Z3 query in a subprocess: full isolation and a hard wall clock, but tens of
  milliseconds per query across thousands of queries. Rejected for now; it remains the fix if Z3's
  own timeout overshoot (one nlsat query with a 1 s limit ran 58 s) becomes a problem in practice.
* Charge a worker death to every input of the job (the first design): simple, but wrong.

## Consequences
* Engine verdicts are sound and reproducible across processes. Within one process, which witness
  is shown and whether the bounded retry was needed can vary.
* Z3's timeout is not a hard wall clock: rare nonlinear real queries can overrun it.
* Sampling narrow nonlinear real preconditions is slow (minutes for hundreds of samples).
