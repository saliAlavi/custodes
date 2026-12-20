# ADR 0011: Refinements found while building Engines 2 and 3

## Context
Phase 3 built the mutant generator, Engine 2 (mutation audit) and Engine 3 (equivalence,
implication, clustering). An adversarial review ran every reported problem and confirmed 10 of
them. Six were in Engine 2 and four were in Engine 3, the encoder or the solver:

- In Engine 2, the dynamic evidence came out wrong in five ways:
  - a cache that the original filled in a sibling module answered for every mutant;
  - a mutant that broke a module-level self-check was counted as KILLED;
  - an input on which the original timed out counted as a difference;
  - `False` and `0` compared as different values;
  - a non-terminating mutant waited for the full per-call limit on every sample.
- Also in Engine 2, an EQUIVALENT verdict that rested on the `float` → Real abstraction was never
  checked in Python.
- In Engine 3, the encoder, the solver and the clustering:
  - a quantifier variable captured an SMT-LIB parameter named `i!q`;
  - clustering assumed equivalence is transitive, which it is not when the specs' `domain_bounds`
    differ;
  - domains that do not overlap gave a silent EQUIVALENT;
  - witnesses depended on machine load, because minimisation rounds were cut off by a wall-clock
    limit.

ADRs 0005, 0007, 0009 and 0010 stay as accepted. This ADR amends them where stated.

## Decision
1. **Every job imports the module directory's sibling modules afresh (amends ADR 0005).** Before
   each job, the worker unloads the modules that the previous job imported from its directory,
   even when both jobs use the same directory. A cache or counter that one job leaves in a sibling
   module therefore cannot decide another job's results. This helps Engine 4 as well as Engine 2.
   State kept in modules outside the job directory (site-packages) still persists; this is a known
   limit.

2. **A job can stop after a number of timeouts (amends ADR 0005).**
   - `ExecutionJob.max_timeouts: int | None` (≥ 1) stops a job after that many calls have hit the
     per-call limit. The worker protocol carries `max_timeouts` and `timeouts` per job, so the count
     survives a resumed worker.
   - The remaining inputs are *not run* (`NOT_RUN_PREFIX`).
   - Engine 2 sets `MUTANT_MAX_TIMEOUTS = 3` for mutant jobs. A mutant that never terminates then
     costs about three time limits, not `min(samples × exec_timeout_s, exec_total_timeout_s)`.

3. **Engine 2's dynamic evidence rules.**
   - A sample is skipped (no evidence either way) when the sandbox did not run it for either
     program, or when the *original* timed out on it, because `F(x)` is then unknown.
   - Results compare as their declared type says. For `int` and `float`, values compare as Python
     numbers, including `bool` (`False == 0`); lists compare element by element.
   - A mutant whose module fails to load in place runs again in a second sandbox batch, with only
     the function rebound after the original module has loaded
     (`mutants.mutant_rebinding_source`). If it still fails to load it is `UNKNOWN`, because a load
     failure is never evidence about the contract.
   - A survivor whose replay could not load is undecided, not a mismatch.

4. **Real-abstracted symbolic verdicts are cross-checked in Python (amends ADR 0004 for
   Engine 2).**
   - An `EQUIVALENT` or `KILLED` verdict whose spec or translation involves `float` is also run
     on the sampled inputs, in the same batch. Python is the reference semantics.
   - A mutant that is concretely a survivor becomes `SURVIVED`, and an `EQUIVALENT` one that differs
     on a sample becomes `KILLED`. Both carry mode `DYNAMIC` and a concrete witness.
   - The `FLOAT_ABSTRACTION` notice lists the reclassified mutants.
   - This is sampling, not proof. A float difference that no sample hits leaves the symbolic verdict
     in place, and the notice still says so.

5. **Undecided mutants count against the CI gate (extends ADR 0009).** SPECS.md §6 defines
   `MKS = killed / (killed + survived)`, and `MutationReport.mks` keeps exactly that. `UNKNOWN`
   mutants are in neither count. They are mutants whose classification failed: Z3 answered unknown
   and the samples did not decide them, or the mutant could not be loaded.
   - `MutationReport.mks_lower_bound = killed / (killed + survived + unknown)` is the score if every
     one of them survived.
   - `AuditReport.failure_reasons` fails the gate when `unknown > 0` and `mks_lower_bound < min_mks`,
     even if `mks` meets the minimum, because an undecided mutant is not a pass.
   - `UNDECIDED_OR_EQUIVALENT` mutants, which no sampled input distinguishes, stay excluded, as
     SPECS.md says.
   - `MutantResult.reason` says why a mutant was classified dynamically, and why an `UNKNOWN` or
     `UNDECIDED_OR_EQUIVALENT` verdict is not a decision.
   - The RLVR reward (Phase 4) uses the same lower bound for its MKS term, so a policy gains
     nothing from specs that make mutant classification fail.

6. **Engine 3 never turns an empty shared domain into a proof.**
   - `check_equivalence` also asks whether `D = D_a ∧ D_b` is satisfiable
     (`QUERY_SHARED_DOMAIN`). `EQUIVALENT` requires both disagreement queries `UNSAT` *and* `D`
     satisfiable.
   - Domain bounds that do not overlap give `UNKNOWN`, plus a `PRECONDITION_DISAGREEMENT` WARNING
     with no witness.
   - `check_implication` returns `UNKNOWN`, not `UNSAT`, when no input satisfies `D ∧ P_a ∧ P_b`.

7. **Clustering does not assume transitivity when bounds differ.** `D_a ∧ D_b` changes from pair to
   pair, so with differing positional `domain_bounds`, `EQUIVALENT` is not transitive.
   `cluster_specs` then compares a candidate with every member of a cluster, not only with its
   first member. Specs that all share the same bounds keep the representative comparison.

8. **The precondition query uses partial exactness (ADR 0010 §4).** Engine 3's query
   `D ∧ (P_a ⊕ P_b)` conjoins only the exactness of the two specs' precondition encodings. The
   postcondition and implication queries conjoin `side_condition(r)` of both encodings.

9. **Quantifier variables cannot capture free symbols.** In unbounded mode, the encoder names a
   Python quantifier's variable `<var>!q`, appending `!` until no constant in the environment or
   an enclosing binder has that name. Python names cannot contain `!`, but SMT-LIB symbols can, and
   Engine 3 encodes one spec over another spec's symbols.

10. **Minimisation is bounded by resources, not by the clock (amends ADR 0007/0010).** Each
    `check_minimized` round runs under the deterministic Z3 budget `rlimit = MINIMIZE_RLIMIT`
    (1,000,000 units, about 0.35 s of CPU on the development host). `config.timeout_ms` is only a
    backstop. Before this, a round was cut at `min(timeout_ms, 1000 ms)` of wall clock, so the kept
    witness, and with it Engine 3's disambiguation prompts, changed with machine load. Witnesses are
    now load-independent as long as the budget ends a round before `timeout_ms` does. With a very
    small `timeout_ms` (tens of milliseconds) the backstop can still win, and minimised witnesses
    may then vary.

## Alternatives
- *Run every mutant in a fresh interpreter.* This removes all shared state, including
  site-packages caches. It costs a process start and an import of the user module per mutant: with
  50 mutants, about 50 × 0.3 s of CPU before any call. Unloading the job directory's modules covers
  the realistic case (helpers next to the module) at almost no cost.
- *Leave unknown mutants out of the gate (the literal SPECS.md formula).* Rejected. A spec could
  pass CI because its mutants are hard to classify, which contradicts "UNKNOWN is never a pass"
  (SPECS.md §2 and CLAUDE.md).
- *Count unknown mutants as survivors in `mks` itself.* Rejected. It would change the score SPECS.md
  defines and the `WEAK_SPEC` threshold semantics. The lower bound is reported next to the score
  and used only by the gate.
- *Prove float verdicts with Z3 floating-point sorts.* Rejected, for the reasons in ADR 0004
  (performance and non-linear float terms). The Python cross-check is sampling and is labelled
  as such.

## Consequences
- An Engine 2 audit can use two sandbox batches instead of one, when a mutant breaks module-level
  code.
- Float-heavy symbolic audits cost more, because they also sample: a 14-mutant float function went
  from 0.24 s to 4.3 s of CPU.
- `MutationReport.samples` can be non-zero in symbolic mode, and `DYNAMIC` mutants can appear
  inside a `SYMBOLIC` report.
- `specaudit audit` can exit 1 on a spec whose MKS meets `--min-mks`, when undecided mutants could
  bring it below. `failure_reasons` says so explicitly. This deviates from the literal SPECS.md §8.1
  text, for the same reason as ADR 0009.
- Engine 3 results, including disambiguation prompts, are identical across fresh processes, given
  the default `timeout_ms`.
