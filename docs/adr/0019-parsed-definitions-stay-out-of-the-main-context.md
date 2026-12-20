# ADR 0019: Parsed SMT-LIB definitions stay out of Z3's main context (amends ADR 0010)

## Context
The first full test run on Python 3.11 with coverage (2026-12-20) failed one test,
`test_the_random_seed_drives_the_generated_inputs`: two draws of the same spec with the same seed,
one right after the other, differed from the 31st input on. The failure came back in 2 of 3 more
full-suite runs, and never when `tests/test_sampling.py` ran alone. Recording every Z3 query of the
test showed the cause.

- The query that produced the 31st input had the same constraints in both draws. Both times,
  though, the solver's model converter held 18 definitions that the query never mentions:
  `post_nonneg := (>= result 0)`, `in_bounds`, `ordered_at` and others. These are the `:named`
  clause names and `define-fun` helpers of the SMT-LIB fixtures that earlier tests had loaded.
  With them present, Z3 eliminated `y` instead of `x` in one draw and returned another model.
- Z3 5.5.0 keeps the `define-fun` helpers and `:named` names of the text that
  `parse_smt2_string` reads in the context that parses it. `Z3_translate` copies them from that
  context into the target with any term it translates (measured; not documented by Z3).
- The SMT-LIB adapter's load-time check (`_check_with_z3`, ADR 0010 §7) parsed every block in
  Z3's main context. Every engine query is built in the main context and translated into a fresh
  context (ADR 0007). Every query after the first SMT-LIB load therefore carried all definitions
  loaded so far. Z3 then returned other models for string and sequence queries: the next set of
  inputs differed as soon as one `.smt2` file had been loaded in the process. An integer-only
  probe query did not show the definitions.
- A model converter entry like `post_nonneg := ...` defines that name only in the model. Verdicts
  did not change, and a model for a later query that uses the same name and sort still satisfies
  that query (both checked). Witnesses and samples did change: a directory audit, an MCP session
  or a test run sampled other inputs depending on which `.smt2` files came first.
- This is the cause behind at least part of what ADR 0010 §1 attributed to Z3's own process-wide
  state. The `fresh_process` tests of `tests/test_search.py` pin a quantified query that is
  `unknown`. Run in one process after the fixtures had been parsed in the main context (the old
  adapter's behaviour), 9 of these 12 tests failed. After audits with the fixed adapter, all 12
  passed.

## Decision
1. **A parse that can define names runs in a private context.** `_check_with_z3` parses each
   block in a new `z3.Context()`. Its terms are never translated out of that context. The
   load-time comparison (`_check_meaning`) translates the encoded clause into the private context
   and compares it there. Translating from the main context is safe because nothing defines names
   there anymore. The private context is freed with the reference terms after loading.
2. **Single-term parses may stay in the main context.** Three parses read a single term:
   - the adapter's sort probes, a `declare-const` and an `assert`;
   - the adapter's subterm sort queries, a rendered term with `decls`;
   - the encoder's SMT-LIB clauses, a rendered clause with `decls`.

   Their text has no `define-fun`, and the adapter's renderer drops every `:named`, keeping only
   `:pattern` annotations. Such a parse stores nothing in the context (measured). A `:named`
   inside a single term would store a name. It cannot reach the encoder from Python specs or SMT-LIB
   files, only from an `SpecIR` that its caller builds with such a clause.
3. **Tests follow the same rule.** The adapter tests compare with Z3's own reading through
   `z3_reading`, which parses in a private context, so no test leaves definitions in the main
   context for the tests after it.
4. **Two regression tests, each in a fresh interpreter.**
   - `test_loading_leaves_no_definitions_in_z3s_main_context`: after loading blocks with a
     shared helper, a block helper and `:named` clauses, a later string query's model holds only
     its own symbols.
   - `test_loading_smtlib_files_does_not_change_the_inputs_sampled_afterwards`: loading the three
     SMT-LIB fixtures one by one leaves a draw unchanged.

   Both failed before this change.
5. **The precautions of ADR 0010 stay.**
   - The `fresh_process` marker stays on the `tests/test_search.py` tests.
   - The per-task fresh interpreter of `custodes bench --jobs N` stays.

   The documented caveats now name this cause and its fix. They no longer claim an unexplained
   process-wide Z3 state. With the fix, the full suite also passes on Python 3.11 with the marker
   off, so the marked tests run in one process in suite order (3,043 passed, ledger F-041). No
   other in-process dependence showed up. The precautions stay because one passing suite cannot
   show that none exists.

## Alternatives
- **Parse in a subprocess.** It isolates completely. But the reference terms would have to come
  back as text and be parsed again, which defines nothing but costs a process per block. The
  private context gives the same isolation for 0.4 ms per block (measured: `z3.Context()` takes
  0.39 ms; loading `smt_lists.smt2` takes 17 ms).
- **Parse in the main context and reset it afterwards.** Z3 has no API that removes parsed
  definitions. `Z3_reset_memory` invalidates every live term.
- **Strip `:named` and `define-fun` before Z3 parses.** That defeats the check. Its purpose is that
  Z3 reads the text exactly as written, and the adapter's own expansion is compared with Z3's.
- **Accept the dependence as Z3 behaviour (the ADR 0010 position).** That was the position before
  the cause was known. The cause is Custodes' own use of the main context, and the fix is local.

## Consequences
- Samples, witnesses and the models engines see no longer depend on the SMT-LIB files loaded
  earlier in the process.
- Models no longer contain definitions from other specs.
- Loading a block costs one more Z3 context, about 0.4 ms.
- Any new code that parses SMT-LIB text with Z3 must follow decision 1 when the text can define
  names. ARCHITECTURE.md §3.5 states the rule.
- Not verified: Z3 versions other than 5.5.0. The copy on translation was measured with 5.5.0
  only; the fix does not depend on it.
