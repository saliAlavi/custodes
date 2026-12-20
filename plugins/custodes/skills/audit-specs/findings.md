# Custodes findings, verdicts and the CI gate

Reference for the `audit-specs` skill. It is copied from sections 2.4, 2.6, 2.7 and 6.4 of the
[Custodes reference](https://github.com/saliAlavi/custodes/blob/main/docs/REFERENCE.md).

## Contents

- [Every finding kind](#every-finding-kind)
- [Verdicts](#verdicts)
- [The mutation kill score](#the-mutation-kill-score)
- [The CI gate and exit codes](#the-ci-gate-and-exit-codes)

## Every finding kind

This is the complete list (the `FindingKind` enum in `reporting/models.py`). The SARIF rule id is
the kind.

| Kind | Severity | From | Meaning | What to do |
|---|---|---|---|---|
| `VACUOUS_PRECONDITION` | CRITICAL | Engine 1 | No input satisfies the domain bounds and preconditions. A minimal set of conflicting clauses is named. Engine 1 stops; Engine 2 is skipped. | Fix the contradictory clauses or bounds. |
| `UNSATISFIABLE_SPEC` | CRITICAL | Engine 1 | No valid input has any allowed result: the postconditions contradict each other or the preconditions. | Make the cases consistent. |
| `TAUTOLOGICAL_POSTCONDITION` | CRITICAL | Engine 1 | Every result is allowed for every valid input (also when there is no postcondition). | Add clauses that constrain `result`. |
| `REDUNDANT_CLAUSE` | WARNING | Engine 1 | The clause follows from the others. Interchangeable duplicates and guards are named. | Optional: remove it. |
| `UNDERSPECIFIED_OUTPUT` | WARNING | Engine 1 | Some valid input allows two different results (witness `r1`, `r2`). | Pin the result, or mark the function `nondeterministic=True`. |
| `PARTIAL_CLAUSE` | WARNING | Engine 1 | The clause can raise in Python on inputs the earlier clauses accept; there it counts as false. | Guard with `implies(...)` or a precondition. |
| `WEAK_SPEC` | WARNING | Engine 2 | The MKS is below the threshold. Lists up to five survivors with diffs and witnesses. The gate fails through the failure reason "mutation kill score ... is below the minimum". | Strengthen the postconditions using the survivors. |
| `PRECONDITION_DISAGREEMENT` | WARNING | Engine 3 | An input that exactly one spec accepts (or, without a witness, domain bounds that do not overlap). | Decide which inputs are valid. |
| `POSTCONDITION_DISAGREEMENT` | WARNING | Engine 3 | An input both specs accept and a result that one allows and the other forbids. | Decide the intended result. |
| `IMPL_VIOLATION` | CRITICAL | Engine 4 | The implementation raises, returns the wrong type, or returns a result that breaks a postcondition on a valid input; in dynamic mode also a call that exceeds the per-call time limit. | Fix the code, or the contract if it is wrong. |
| `IMPL_UNVERIFIED` | WARNING | Engine 4 | Engine 4 ended `UNKNOWN`: no proof and no conclusive sample (or the module could not be loaded in the sandbox). The gate fails ("the implementation is not verified (unknown)"). | Read the reason; make the module loadable; raise time limits. |
| `PROOF_CONTRADICTED` | WARNING | Engine 4 | Z3 proved the contract, but running the implementation on a sampled valid input breaks it. The verdict is `VIOLATED` (the `IMPL_VIOLATION` next to it fails the gate). The message names the input and the cause: the `float` abstraction, a character above U+2FFFF, a call that does not finish in time, or a symbolic model that does not match the code. | Fix the code or the contract for that input; for floats, use tolerances. |
| `PROOF_UNCHECKED` | INFO | Engine 4 | Z3 proved the contract, but the cross-check could not run the implementation (for example no valid input exists, or the module does not load in the sandbox). The verdict rests on the proof alone. | Read the reason. |
| `SOLVER_UNKNOWN` | WARNING | Engines 1 to 4 | Z3 answered unknown for a query (timeout, or quantifiers too hard). Never a pass. On a hard-gate check the gate fails; elsewhere the engine falls back to sampling or leaves the check undecided. | Raise `--timeout-ms`, simplify the clause, add domain bounds; for quantifiers, raise `quantifier_bound` (API). |
| `UNSUPPORTED_SPEC` | CRITICAL | loader | A file or function could not be loaded: missing or unreadable path, syntax error, unsupported type or construct, `--fn` not found. Also a contract that is not audited (on a method, a nested function, a function inside an `if`/`try`/`with`/`for`/`while` block, or applied without `@`), and a contracted function that may be rebound. | Fix the construct or the path; move the contract to a module-level function. |
| `SYMBOLIC_FALLBACK` | INFO | Engines 2, 4 | The code was run on samples instead of being translated to Z3 (loops, calls to non-builtin functions, list literals and other unsupported constructs, module code that can change at run time what a name refers to; for mutants also an UNKNOWN query, while Engine 4 reports an UNKNOWN query as `SOLVER_UNKNOWN`). The result is bounded evidence, not a proof. | Accept it, or write the function without loops for a proof. |
| `FLOAT_ABSTRACTION` | INFO | Engines 1 to 4 | `float` values were analysed as exact real numbers. | Do not trust exact float equalities; use tolerances and runtime checks. |
| `STRING_ABSTRACTION` | INFO | Engines 1 to 4 | `str` values were analysed as Z3 strings, whose characters end at U+2FFFF. | Usually nothing; matters only for characters above U+2FFFF. |
| `WITNESS_REPLAY_MISMATCH` | WARNING | Engines 1 to 4 | A witness from Z3 does not reproduce in Python, usually because of the float abstraction. The symbolic verdict is kept. | Treat that verdict with care; check the input by hand or with a runtime check. |

## Verdicts

**Implementation status** (Engine 4; the terminal shows the upper-case form, JSON the lower-case
form):

| Status | Meaning |
|---|---|
| `VERIFIED_PROVEN` | Z3 proved that the implementation satisfies the contract for every valid input, and running it on the cross-check samples agreed (or no sample could run, which a `PROOF_UNCHECKED` note says). |
| `VERIFIED_BOUNDED` | The implementation satisfied the contract on every sampled valid input. Not a proof. |
| `VIOLATED` | A valid input exists on which the implementation raises, returns a value of the wrong type, or returns a value that breaks a postcondition. In dynamic mode a call that does not finish within the per-call time limit (2 s by default) also counts as a violation. The counterexample shows it. A run that contradicts a Z3 proof also gives `VIOLATED`. |
| `UNKNOWN` | No decision: Z3 was undecided and no sample was conclusive, or the module could not be loaded. |
| `NOT_APPLICABLE` | There is no implementation (SMT-LIB2 specs). |

**Mutant status** (Engine 2):

| Status | Meaning | Counted in MKS? |
|---|---|---|
| `killed` | The contract rejects the mutant on some valid input. | yes |
| `survived` | On some valid input the mutant behaves differently from the original, and the contract accepts the mutant's result. | yes |
| `equivalent` | Z3 proved that the mutant behaves like the original on every valid input. | no |
| `undecided_or_equivalent` | Dynamic mode: no sample showed a difference. Maybe equivalent, not proved. | no |
| `unknown` | Could not be classified (for example Z3 timed out and no sample was conclusive). | only in the lower bound |

**Equivalence status** (Engine 3): `EQUIVALENT` (both disagreement queries are UNSAT),
`INEQUIVALENT` (a witness was found), `UNKNOWN` (not decided). In a disagreement, each spec
**ACCEPTS** or **REJECTS** an input, and **ALLOWS** or **FORBIDS** an output.

## The mutation kill score

```text
MKS             = killed / (killed + survived)
MKS lower bound = killed / (killed + survived + unknown)
```

Equivalent and undecided mutants are not counted. The lower bound is the score you would get if
every unclassified mutant survived. When no mutant behaves differently from the original, the MKS
is undefined (`null` in JSON). The default threshold is 0.85 (`--min-mks`).

## The CI gate and exit codes

The **CI gate** is the pass/fail verdict of `custodes audit`. The report lists every reason it
fails (`failure_reasons`); it passes (`passed: true`) when there is none. The gate fails on:

1. any CRITICAL finding, including a file or function that could not be loaded and a contract
   that Custodes does not audit (for example on a method, see [6.2](https://github.com/saliAlavi/custodes/blob/main/docs/REFERENCE.md#52-what-custodes-reads));
2. a hard-gate Engine 1 check (vacuous precondition, unsatisfiable spec, tautological
   postcondition) that Z3 could not decide;
3. an implementation that is not verified (`VIOLATED` or `UNKNOWN`; `NOT_APPLICABLE` is exempt);
4. an MKS below the minimum;
5. unknown mutants that could bring the score below the minimum (the lower bound is below it).

Every command uses the same **exit codes**:

| Code | Meaning |
|---|---|
| `0` | Passed: the audit gate passed, the specs are proved equivalent, the candidates agree, or the benchmark passed (with `bench --model`: every task was scored). |
| `1` | The check ran and failed: the gate failed, the specs are not proved equivalent, the candidates disagree, a trap was missed. |
| `2` | Usage, load or internal error: bad options, nothing could be loaded, the LLM is not available, a `bench --model` task could not be scored, the output could not be written, or a bug. |

Exit code 1 never means a crash. It means "the gate failed", not "there are findings".
`REDUNDANT_CLAUSE`, `UNDERSPECIFIED_OUTPUT`, `PARTIAL_CLAUSE` and INFO notes alone give exit
code 0. Besides any CRITICAL finding, the gate fails on two WARNING findings, `WEAK_SPEC` (the
kill score is below the minimum) and `IMPL_UNVERIFIED` (the implementation check was
undecided), when a hard-gate check is undecided, and when undecided mutants could bring the
kill score below the minimum.
