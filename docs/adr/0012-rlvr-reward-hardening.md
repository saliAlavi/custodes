# ADR 0012: RLVR reward rules that resist reward hacking

## Context
SPECS.md §7.2 defines the reward of a candidate spec. A hard validity gate comes first, then four
weighted terms:

- implementation consistency: 0.20;
- mutation kill score (MKS): 0.30;
- precondition equivalence with the gold spec: 0.20;
- postcondition equivalence on the shared valid domain: 0.30, or 0.15 for a one-way implication.

The reward is meant for reinforcement learning, so a policy is optimised *against* it.

Phase 4b ran an adversarial review that tried to reward-hack the literal formula with real engine
runs. It confirmed seven ways to score well with wrong specs, or to score badly with correct ones:

- **R1 (narrowing bounds).** Candidate `domain_bounds` silently narrowed the comparison domain
  `D_c ∧ D_g`. `ensures result == 0` with one-point bounds scored **1.0** on `withdraw`, through the
  `@spec_meta` decorator path as well.
- **R2 (float abstraction).** A spec that differs from the gold only under Python float semantics
  scored 1.0, because Engines 3 and 4 judge in Real arithmetic.
- **R3 and R4 (unknown as credit).** A Z3-hard condition (a Pell equation) made a mutant's symbolic
  survival query, or Engine 4's proof, end `UNKNOWN`. The sampled fallback then turned the
  `UNKNOWN` into credit: the mutant was "killed", or the implementation "verified bounded".
- **R5 (exact threshold).** A weak spec that forbids exactly the mutants' outputs reached exactly
  **0.85**, the "good" threshold: 0.2 + 0.3 + 0.2 + 0.15.
- **R6 (one-point precondition).** A precondition admitting a single input, with a nonsense
  postcondition, scored 0.8.
- **R7 (load-dependent reward).** The reference implementation timing out on an input the
  candidate steered the sampler to counted as a violation. The reward then depended on machine
  load.

The reviewers also found two problems that are not exploits:

- R8: a correct spec that needs induction to compare with the gold scores 0.70.
- R9: one Z3 query ran 35 s against a 5 s timeout.

The dataset review found four problems:

- F1: a reference implementation that runs in O(total).
- F2: a trap description that was wrong.
- F3: three tasks that were the same function.
- F4: three implausible min/max tautologies.

ADR 0009 (undecided gate checks score 0) and ADR 0011 §5 (unknown mutants count in the MKS
denominator) already apply to the reward. This ADR records the further rules. The module docstring
of `src/specaudit/bench/reward.py` is the normative text.

## Decision
1. **Effective preconditions.** When a candidate's `domain_bounds` differ from the gold's, each
   spec's bounds become precondition clauses `lo <= name <= hi`. Bounds cannot shrink the comparison
   domain any more (R1).

2. **Postcondition credit accounts for excluded inputs.**
   - Unless the preconditions are proved equivalent, `equivalent` (0.30) and
     `candidate_implies_gold` (0.15) also need the query below to be UNSAT, with no input the gold
     accepts and the candidate rejects on which the gold forbids some result:

     `D_g ∧ P_g ∧ ¬(D_c ∧ P_c) ∧ ¬Q_g(r)`
   - If that query is SAT or UNKNOWN, `equivalent` becomes `gold_implies_candidate` (0.15) and
     `candidate_implies_gold` earns nothing (R1, R6).
   - This deviates from the literal "on the shared valid domain" of SPECS.md §7.2. On inputs its
     precondition rejects, a candidate allows every result. A wider candidate precondition is not
     affected; it only loses the 0.20.

3. **The MKS term is a lower bound over adjusted counts.** It is
   `killed / (killed + survived + unknown)`, or `1` when no mutant is behaviourally distinct.
   `RewardBreakdown.mks` still reports Engine 2's raw MKS, and `mks_component` reports the term.
   Engine 2's counts are adjusted three ways:
   - **(a)** A mutant that ran on samples because its symbolic classification was `UNKNOWN` counts
     as unknown unless the samples showed it to survive (R3).
   - **(b)** When the preconditions are not proved equivalent, consider a mutant that the
     candidate's run cannot tell apart from the reference but the *gold's* own Engine 2 run can.
     It counts as survived when there is evidence that it deviates only where the candidate says
     nothing; otherwise it counts as unknown. A proved-empty shared domain makes every mutant the
     gold's run tells apart a survivor. Engine 2 runs on the gold are memoised per process (an LRU
     of 16, keyed by the gold, the implementation and the configuration), because scoring many
     candidates for one task needs the same run each time (R6).
   - **(c)** Unless the postconditions are proved equivalent, one virtual mutant counts against
     the score. It is the implementation that differs from the reference exactly where the two specs
     disagree. It counts as survived when a disagreement was shown, otherwise as unknown (R5).

4. **Implementation consistency needs a decision.**
   - `VERIFIED_BOUNDED` earns the 0.20 only when the implementation could not be analysed
     symbolically at all. If Engine 4's symbolic proof ran and ended `UNKNOWN`, the term is 0 (R4).
   - A dynamic violation that is only a per-call *timeout* goes to the Python cross-check: a timeout
     on an input the gold accepts is inconclusive, while one on an input only the candidate accepts
     stays a violation (R7).

5. **Python cross-check with floats.**
   - When `float` is involved, the reference implementation runs on sampled inputs of both specs,
     and both specs are evaluated in Python on those inputs and outputs and on every surviving
     mutant's witness.
   - A contradiction withdraws the impl or postcondition credit that the Real abstraction granted
     (R2).
   - This is sampling. It can only take credit away.

6. **Consequence (the property the tests pin).** A candidate scores 0.85 or more only if Z3 proved
   both its effective preconditions and its postconditions equivalent to the gold's.
   - Without precondition equivalence the total is at most 0.8.
   - With only partial postcondition credit, rule 3(c) adds a survivor or an unknown mutant, so the
     total stays strictly below 0.85.
   - Planted weak and inequivalent traps therefore cannot sit at the threshold by luck.

7. **Gate codes and edge cases**, from the Phase 4a implementation:
   - Gate codes: `SIGNATURE_MISMATCH` (parameter names, types and order, and the return type; the
     function name is not compared), `UNSUPPORTED_SPEC`, `SPEC_PARSE_ERROR` (from
     `score_candidates` only) and `UNDECIDED_GATE_CHECK: <checks>` (ADR 0009).
   - An MKS of `None` counts as 1.0 only when no mutant is unknown. With unknown mutants the
     lower bound applies, so all-unknown scores 0.

8. **Rejected or kept as known limits.**
   - **R8 is kept.** A correct candidate that Z3 cannot prove equivalent earns no postcondition
     credit, because `UNKNOWN` is never a pass. The typical case is all-pairs against adjacent-pairs
     sortedness, which needs induction; such a candidate scores below 0.70.
   - **R9** is Z3's cancellation overshoot under CPU throttling, which is already known from
     Phase 2. Rules 2 to 4 make such an `UNKNOWN` cost credit rather than earn it. A process-level
     CPU limit for RLVR scoring workers is the operational remedy.
   - **R6 is only partly closed.** A mutant that is wrong both inside the candidate's narrower
     domain and outside it keeps the candidate's `KILLED`. One-input preconditions therefore score
     about 0.35–0.6, not near 0. Closing it fully would need Engine 2 to run on the gold's domain
     with the candidate read as `P_c ⇒ Q_c`.

9. **Dataset (F1–F4).**
   - `scheduling-04` now has an O(1) `divmod` reference.
   - The `access_control-01` weak-trap description is corrected.
   - `scheduling-02` (now `book_seat`: the nearest free seat, a loop, dynamic mode) and
     `data_validation-03` (now a reservation with a per-order maximum and safety stock) replace two
     tasks that duplicated `access_control-05`.
   - Three min/max-identity tautologies are replaced with or-joined bounds, as real specs get
     wrong.
   - The suite still has 25 tasks, 5 per domain.

## Alternatives
- *Keep the literal SPECS.md §7.2 formula.* Rejected. It hands a policy several reliable ways to
  reach 0.85–1.0 with wrong specs, which defeats the purpose of an RLVR reward.
- *Reject any candidate whose bounds or preconditions differ from the gold's.* Rejected. That
  would penalise wider preconditions and equivalent rephrasings that the formula is meant to
  credit.
- *Raise the trap threshold, or rescale the weights.* Rejected. It hides the symptom, and the
  weights are part of SPECS.md.
- *Run Engine 2 on the gold's domain with the candidate's contract read as `P_c ⇒ Q_c`.* This
  would close R6 fully, but it needs a new Engine 2 mode. It is left as follow-up.

## Consequences
- The reward is no longer the literal SPECS.md §7.2 formula. It is that formula with every
  `UNKNOWN`, narrowing or abstraction gap resolved against the candidate. The gold spec still
  scores exactly 1.0, and every trap in `starter_25` is caught.
- Scoring a candidate whose preconditions differ from the gold's costs one more Engine 2 run (on
  the gold, memoised) and up to two more Z3 queries. With `float`, it also costs a sandbox job for
  the cross-check.
- The module docstring of `bench/reward.py` must stay in step with these rules. Changing a rule
  means a new ADR.
