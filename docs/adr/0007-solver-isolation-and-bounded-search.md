# ADR 0007: One Z3 context per query, and an exact bounded retry for quantified queries

## Context
Phase 1 testing showed two problems with Z3 used directly:

1. **History dependence.** All queries shared Z3's main context. The same query repeated in one
   process returned different models (x = 2, 2, 1000003, -900001), and a quantified sequence query
   was SAT in 7 ms when run alone but UNKNOWN after the 20 s timeout when 14 unrelated queries ran
   first. A verdict or witness could therefore depend on what was audited before it, which breaks
   SPECS.md §2 ("deterministic solvers").
2. **Incomplete quantifier reasoning.** Ordinary specs such as "result is the maximum of xs"
   (`forall(result >= xs[i]) ∧ exists(result == xs[i])`) are satisfiable, but Z3 answers `unknown`
   ("incomplete quantifiers"). If the engines report that as `SOLVER_UNKNOWN`, correct specs fail
   the vacuity gate.

## Decision
* `solver.check` / `check_minimized` translate the constraints into a fresh `z3.Context` for every
  query and translate the model back to the caller's context. Callers are unchanged.
* The encoder gets a bounded mode (`quantifier_bound = B`). Each Python-clause quantifier is expanded
  over `lo + j`, `j < B`, and records an exactness side condition `hi - lo ≤ B` (ARCHITECTURE §4.2).
  Under the side condition the expansion is equal to the quantified formula.
* `engines/search.py` runs the unbounded query first. Only if it is `unknown`, it retries with
  `B = AuditConfig.quantifier_bound` (default 8) plus the side conditions. A bounded SAT is a genuine
  witness; a bounded UNSAT is reported as `unknown` ("no witness with quantifier ranges ≤ B"), never
  as a proof. All engines use `search` for their satisfiability questions.

## Alternatives
* Keep the shared context and only reset it between files: still order-dependent within a file.
* `z3.Context` per engine run: fewer translations, but a witness would still depend on the earlier
  queries of the same run.
* Always bound lists (bounded model checking only): loses the unbounded proofs that make
  `VERIFIED_PROVEN` and the tautology/vacuity UNSAT verdicts meaningful.
* Treat `unknown` as "satisfiable": unsound; rejected by SPECS.md §2.

## Consequences
* Each query pays the cost of creating a context and translating terms (milliseconds).
* Witnesses are reproducible for a query regardless of process history (tested).
* A bounded witness is always replayed through the concrete evaluator, like every witness.
* Specs whose only witnesses need ranges longer than `B` stay `unknown`; users can raise
  `quantifier_bound` (max 64).
