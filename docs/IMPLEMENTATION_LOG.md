# Implementation log

> **Name note (ADR 0018, 2026-12-20).** The project was renamed from its working name SpecAudit
> to **Custodes** before its first release. The entries before F-037 are kept as written: read
> `specaudit` as `custodes`, `src/specaudit/` as `src/custodes/`, `SpecAuditError` as
> `CustodesError` and `SPECAUDIT_*` as `CUSTODES_*`.

## Summary
| ID | Capability | Status | Module(s) | Tests | Date |
|----|------------|--------|-----------|-------|------|
| F-001 | Project skeleton, config, errors, solver wrapper, report models | done | pyproject.toml, config.py, errors.py, solver.py, reporting/models.py | tests/test_solver.py | 2026-12-11 |
| F-002 | Typed IR schema and safe AST parser | done | ir/schema.py, ir/parser.py | tests/test_parser.py | 2026-12-11 |
| F-003 | Concrete IR evaluator (Python semantics) | done | ir/evaluator.py | tests/test_evaluator.py | 2026-12-11 |
| F-004 | Z3 encoder (specs) and SSA translator (loop-free functions) | done | ir/z3_encoder.py, ir/module_scope.py | tests/test_z3_encoder.py | 2026-12-11 |
| F-005 | Contract decorators with optional runtime checks | done | contracts.py, \_\_init\_\_.py | tests/test_contracts.py | 2026-12-11 |
| F-006 | Adapter port/registry and static Python adapter | done | adapters/base.py, adapters/python_adapter.py | tests/test_python_adapter.py | 2026-12-11 |
| F-007 | Phase 1 gate: adapter → SpecIR → Z3 end to end, differential tests | done | (tests only) | tests/test_ir_and_z3.py | 2026-12-11 |
| F-008 | Per-query Z3 context isolation | done | solver.py | tests/test_solver.py | 2026-12-11 |
| F-009 | Bounded-quantifier witness search (encoder bounded mode + engines/search.py) | done | ir/z3_encoder.py, engines/search.py | tests/test_search.py, tests/test_z3_encoder.py | 2026-12-11 |
| F-010 | Engine 1: vacuity, consistency and tightness auditor | done | engines/vacuity.py | tests/test_vacuity.py | 2026-12-11 |
| F-011 | Valid-input sampling (boundary, Z3-guided, Hypothesis) | done | engines/sampling.py | tests/test_sampling.py | 2026-12-11 |
| F-012 | Sandboxed execution runtime | done | runtime/{base,sandbox,worker}.py | tests/test_sandbox.py, tests/test_sandbox_recovery.py | 2026-12-11 |
| F-013 | SMT-LIB2 adapter | done | adapters/smtlib_adapter.py, adapters/base.py | tests/test_smtlib_adapter.py | 2026-12-11 |
| F-014 | Engine 4: implementation verifier (symbolic + dynamic) | done | engines/verifier.py | tests/test_verifier.py | 2026-12-11 |
| F-015 | CI verdict reasons; STRING_ABSTRACTION disclosure | done | reporting/models.py, ir/schema.py, engines/{vacuity,verifier}.py | tests/test_reporting_models.py | 2026-12-11 |
| F-016 | Deterministic AST mutant generator | done | engines/mutants.py | tests/test_mutants.py | 2026-12-11 |
| F-017 | Engine 2: mutation auditor (symbolic + dynamic) and MKS | done | engines/mutation.py, engines/_common.py | tests/test_mutation.py | 2026-12-11 |
| F-018 | Engine 3: equivalence, implication, clustering, disambiguation questions | done | engines/equivalence.py | tests/test_equivalence.py | 2026-12-11 |
| F-019 | Phase 3 runtime/solver/encoder refinements (fresh sibling modules, max_timeouts, rlimit minimisation, capture-free quantifier names) | done | runtime/{base,worker,sandbox}.py, solver.py, ir/z3_encoder.py | tests/test_sandbox.py, tests/test_solver.py, tests/test_z3_encoder.py | 2026-12-11 |
| F-020 | Undecided mutants in the CI verdict; per-mutant reasons | done | reporting/models.py, engines/mutation.py | tests/test_reporting_models.py, tests/test_mutation.py | 2026-12-11 |
| F-021 | Benchmark schema, RLVR reward (hardened) and runner | done | bench/{schema,reward,runner}.py, adapters/python_adapter.py | tests/test_reward_unit.py | 2026-12-12 |
| F-022 | starter_25 benchmark dataset (25 tasks, 5 domains, 75 traps) | done | bench/datasets/starter_25.jsonl | tests/test_bench_and_reward.py | 2026-12-12 |
| F-023 | `fresh_process` test marker for Z3-history-dependent tests | done | tests/conftest.py | tests/test_search.py | 2026-12-12 |
| F-024 | Application use cases (audit, diff, verify, score, disambiguate) | done | api.py | tests/test_api.py | 2026-12-12 |
| F-025 | Terminal reports (rich) | done | reporting/terminal.py | tests/test_terminal.py | 2026-12-12 |
| F-026 | SARIF 2.1.0 export | done | reporting/sarif.py | tests/test_sarif.py | 2026-12-12 |
| F-027 | Optional LLM spec generator (Anthropic, OpenAI) | done | llm/generator.py | tests/test_llm_generator.py | 2026-12-12 |
| F-028 | `specaudit` CLI, examples, GitHub workflow example | done | cli.py, examples/, .github/workflows/specaudit-example.yml | tests/test_cli_and_sarif.py | 2026-12-12 |
| F-029 | Phase 5 hardening (13 review findings, lead review fixes) | done | cli.py, config.py, adapters/base.py, reporting/{models,sarif}.py, llm/generator.py, bench/{reward,runner}.py, pyproject.toml | the five Phase 5 test files | 2026-12-12 |
| F-030 | MCP stdio server (4 tools, strict arguments, cancellation, one call at a time) | done | mcp_server.py, cancellation.py, errors.py, solver.py, runtime/sandbox.py, api.py | tests/test_mcp_server.py | 2026-12-12 |
| F-031 | Seeded sampler replaces Hypothesis (determinism under unrelated imports) | done | engines/sampling.py, pyproject.toml | tests/test_sampling.py | 2026-12-12 |
| F-032 | Phase 6 completeness fixes (SARIF load-error rule, missing audit paths, cluster_specs default, Witness.not_returned, CLI output via terminal.py, install hint) | done | reporting/{sarif,terminal,models}.py, cli.py, engines/{equivalence,mutation,verifier}.py, llm/generator.py | tests/test_{sarif,cli_and_sarif,terminal,equivalence,verifier,llm_generator}.py | 2026-12-12 |
| F-033 | README, CHANGELOG, docs/USAGE.md | done | README.md, CHANGELOG.md, docs/USAGE.md | (commands run by hand; see entry) | 2026-12-12 |
| F-034 | Post-Phase-6 review fixes (cancellation everywhere, Z3 objects freed in the lock, queued calls off the transport's threads, sampler magnitudes, CLI pipe/locale/path robustness) | done | ir/evaluator.py, solver.py, api.py, mcp_server.py, cancellation.py, errors.py, cli.py, reporting/terminal.py, engines/{sampling,mutation}.py | tests/test_{cancellation,mcp_server,sampling,mutation,cli_errors}.py | 2026-12-18 |
| F-035 | Ground-truth bug hunt fixes (proofs cross-checked by execution, no silently dropped contracts, analyse exactly what runs, sandbox runs modules as Python does, SMT-LIB2 means what Z3 reads, float overflow, list aliasing) | done | adapters/*, ir/*, contracts.py, runtime/*, config.py, solver.py, engines/*, reporting/*, cli.py, api.py, mcp_server.py, bench/* | tests/test_{sandbox_fidelity,python_adapter,parser,z3_encoder,verifier,mutation,smtlib_adapter,cancellation,cli_errors,...}.py | 2026-12-18 |
| F-036 | User manual (motivation, concepts, tutorial, use cases, contract guide, report guide, reference, limits, FAQ) | done | docs/MANUAL.md | (every example run; independent fact-check) | 2026-12-18 |
| F-037 | Rename SpecAudit → Custodes (distribution, import package, command, env vars, error base class, SARIF keys, SMT-LIB2 attributes) | done | src/custodes/** (moved), tests/**, living docs | the full suite | 2026-12-20 |
| F-038 | Open-source distribution: PyPI metadata, LICENSE, CITATION.cff, community files, CI and release workflows, Dependabot, reusable GitHub Action | done | pyproject.toml, action.yml, .github/**, LICENSE, CITATION.cff, CONTRIBUTING.md, SECURITY.md, CODE_OF_CONDUCT.md | tests/test_packaging.py, tests/test_github_action.py | 2026-12-20 |
| F-039 | Claude Code plugin and marketplace (MCP server via uvx, `audit-specs` skill) | done | .claude-plugin/marketplace.json, plugins/custodes/** | tests/test_packaging.py | 2026-12-20 |
| F-040 | Same behaviour on Python 3.11 to 3.15 (huge-int display in violation messages, suite record nesting limit) | done | contracts.py, bench/runner.py | tests/test_{contracts,bench_and_reward,z3_encoder}.py | 2026-12-20 |
| F-041 | SMT-LIB parsing stays out of Z3's main context (loaded `.smt2` files no longer change later samples and witnesses) | done | adapters/smtlib_adapter.py | tests/test_{smtlib_adapter,sampling}.py | 2026-12-20 |
| F-042 | License changed to MITNC-1.0, a source-available license (amends F-038's Apache-2.0) | removed | LICENSE, pyproject.toml, CITATION.cff, plugins/custodes/.claude-plugin/plugin.json, README.md | tests/test_packaging.py | 2026-12-20 |
| F-043 | User manual rewritten as a guide with runnable examples, including a chapter on AI coding agents; full reference split out | done | docs/MANUAL.md, docs/REFERENCE.md, docs/examples/, tests/manual_examples.py | tests/test_manual.py | 2026-12-20 |
| F-044 | Test suite portable to the C locale (GitHub's runners): the reward test that relied on a 64 MB limit stopping the worker is split | done | tests/interpreter_footprint.py, tests/test_reward_unit.py, tests/test_sandbox.py | tests/test_reward_unit.py, tests/test_sandbox.py | 2026-12-20 |
| F-045 | `custodes audit-tests`: static checks of test suites and mutation testing of the functions they import (expansion spec v0.2, milestone 1) | done | testaudit/, runtime/{pytest_runner,pytest_bootstrap,processes}.py, runtime/base.py, engines/mutants.py, reporting/, cli.py, api.py | tests/test_audit_tests_{static,mutation,cli}.py, tests/test_{sarif,terminal,manual}.py | 2026-12-20 |
| F-046 | License changed back to Apache-2.0, with a NOTICE file (replaces F-042's MITNC-1.0) | done | LICENSE, NOTICE, pyproject.toml, CITATION.cff, plugins/custodes/.claude-plugin/plugin.json, README.md | tests/test_packaging.py | 2026-12-20 |
| F-047 | Linux, macOS and Windows: sandbox modes (`linux-rlimit`, `posix-basic`, `subprocess-timeout`) reported in every report that ran code (expansion spec v0.2, milestone 2) | done | runtime/{capabilities,windows_job,processes,worker,sandbox,pytest_runner,pytest_bootstrap}.py, reporting/, config.py, cli.py, mcp_server.py, .github/workflows/ci.yml | tests/test_sandbox_modes.py, tests/test_sandbox.py, tests/test_sarif.py | 2026-12-22 |
| F-048 | Incremental runs: `--changed-only` / `--base REF` on `audit` and `audit-tests`, `NO_TARGETS`, and the action's `mode`, `base-ref`, `min-mks` inputs (expansion spec v0.2, milestone 3) | in-progress | changes.py, api.py, testaudit/suite.py, reporting/, cli.py, action.yml | tests/test_changes.py, tests/test_github_action.py | 2026-12-22 |
| F-049 | icontract and deal contracts read as clauses with `--libraries` (expansion spec v0.2, milestone 4) | done | adapters/{library_contracts,python_adapter,base,smtlib_adapter}.py, ir/{module_scope,schema,z3_encoder}.py, engines/mutation.py, config.py, api.py, reporting/, cli.py | tests/test_library_contracts.py, tests/fixtures/libraries/ | 2026-12-22 |
| F-050 | Benchmark report (`bench --report-md`), failure modes, test-suite tasks and the offline regression corpus; the MCP tool `audit_tests`; the plugin's `audit-tests` skill; documents that open with the test audit (expansion spec v0.2, milestone 5) | done | bench/{failure_modes,schema,reward,runner}.py, bench/datasets/regression.jsonl, reporting/{markdown,terminal}.py, mcp_server.py, mcp_test_audit.py, cli.py, errors.py, plugins/custodes/, .github/workflows/ci.yml | tests/test_bench_report.py, tests/test_mcp_audit_tests.py, tests/test_mcp_server.py, tests/test_packaging.py | 2026-12-22 |
| F-051 | The same results on Windows: expression depth 32 on every platform (pydantic-core's Windows serialiser limit), host-independent SARIF file URIs, and the portable tests fixed for Windows | done | ir/parser.py, reporting/sarif.py | tests/test_parser.py, tests/test_sarif.py, tests/test_python_adapter.py, tests/test_sandbox_modes.py | 2026-12-22 |
| F-052 | Documentation by situation: a short README and manual, a guide for AI agents, a tested index of examples, and a CI workflow for tests that works | in-progress | README.md, docs/MANUAL.md, docs/AI_AGENTS.md, docs/examples/README.md | tests/test_manual.py, tests/test_packaging.py, tests/test_cli_and_sarif.py | 2026-12-23 |

## Entries
### F-001 Project skeleton  (status: done)
- What: package skeleton, `AuditConfig`, exception hierarchy, seeded/time-limited Z3 access with
  model → Python conversion, all report models.
- Where: `src/specaudit/{config,errors,solver}.py`, `src/specaudit/reporting/models.py`.
- Tests: `tests/test_solver.py` (SAT/UNSAT/UNKNOWN, minimisation, string/sequence/power/quantified
  model values, cross-process determinism).
- Decisions: ADR 0001, ADR 0007.
- Known limits: the report models' derived properties are tested in `tests/test_reporting_models.py`
  (added with F-015); the rest is exercised through the engines.

### F-002 Typed IR and parser  (status: done)
- What: typed expression IR and a parser that never executes code (`ast` only).
- Where: `src/specaudit/ir/schema.py`, `src/specaudit/ir/parser.py` (`parse_expression`,
  `parse_clause`, `build_spec`, `parse_signature`, `parse_annotation_text`).
- Tests: `tests/test_parser.py` (grammar, typing rules, error columns, depth limit, hostile input).
- Decisions: ADR 0002, ADR 0008 (pow node, depth limit 64).
- Known limits: slices, comprehensions, dict/set/tuple types are outside the grammar (by design).

### F-003 Concrete evaluator  (status: done)
- What: evaluates IR with Python semantics; `clause_holds`/`all_hold`/`failing_clauses`.
- Where: `src/specaudit/ir/evaluator.py`.
- Tests: `tests/test_evaluator.py` (Hypothesis differential against Python itself).
- Decisions: ADR 0002, ADR 0004, ADR 0008 (`EvaluationLimitError`).

### F-004 Z3 encoder and translator  (status: done)
- What: IR → Z3 with definedness; `encode_spec`; SSA translation of loop-free function bodies;
  module-scope resolution of rebound builtins and foreign decorators.
- Where: `src/specaudit/ir/z3_encoder.py`, `src/specaudit/ir/module_scope.py`.
- Tests: `tests/test_z3_encoder.py`; differential tests in `tests/test_ir_and_z3.py`.
- Known limits: loops, calls to user functions, comprehensions → not symbolic (dynamic fallback).

### F-005 Contract decorators  (status: done)
- What: `@requires`, `@ensures`, `@invariant`, `@spec_meta`; metadata on the function; runtime
  checks when `SPECAUDIT_RUNTIME_CHECK=1`.
- Where: `src/specaudit/contracts.py`, re-exported from `specaudit`.
- Tests: `tests/test_contracts.py`.
- Known limits: methods are not runtime-checked (unannotated `self`), consistent with the adapter.

### F-006 Adapters (port + Python)  (status: done)
- What: `SpecAdapter` protocol, suffix registry, static Python adapter (decorators and docstrings).
- Where: `src/specaudit/adapters/{base,python_adapter}.py`.
- Tests: `tests/test_python_adapter.py`.

### F-007 Phase 1 gate  (status: done)
- What: end-to-end adapter → SpecIR → Z3 checks; three Hypothesis differential suites
  (evaluator vs encoder on random typed expressions; translator vs running random loop-free
  functions; int fragment vs Python).
- Tests: `tests/test_ir_and_z3.py`. Last full run: 1312 passed (2026-12-11), mypy strict clean,
  ruff clean.

### F-008 Per-query Z3 context isolation  (status: done)
- What: every query runs in a fresh `z3.Context`; models are translated back to the caller's context.
- Where: `src/specaudit/solver.py` (`_isolated_solver`, `_returned`).
- Tests: `tests/test_solver.py::test_identical_queries_in_one_process_return_identical_models`,
  `..._minimized_...`, `test_model_is_returned_in_the_context_of_the_constraints`
  (3 of the 4 new tests fail with the shared-context implementation).
- Decisions: ADR 0007.

### F-009 Bounded-quantifier witness search  (status: done)
- What: when Z3 answers UNKNOWN on a quantified query, retry with every Python quantifier
  expanded exactly over at most `quantifier_bound` indices under the side condition `exact`; a
  bounded SAT is a genuine witness, a bounded UNSAT is reported as UNKNOWN naming the bound.
- Where: `src/specaudit/ir/z3_encoder.py` (`Encoded.exact`, `quantifier_bound=`,
  `SpecEncoding.side_condition`), `src/specaudit/engines/search.py` (`search`, `SearchOutcome`).
- How to use: `search(build, config)` with `build(bound) -> (constraints, symbols)`.
- Tests: `tests/test_search.py` (21: Hypothesis soundness, the max spec, no UNSAT from the
  retry, determinism, pass-through) and 48 bounded-mode tests in `tests/test_z3_encoder.py`
  (exactness property over 800 random quantified expressions).
- Decisions: ADR 0007, ADR 0010 §1–§4 (history dependence, expansion cap 4096, bounded-only
  mode, partial exactness).
- Known limits: `SearchOutcome.elapsed_ms` (sum of both attempts) is checked only for > 0; a
  bounded UNKNOWN reason carries a suffix with the bounded query's reason.

### F-010 Engine 1 vacuity auditor  (status: done)
- What: the six checks of SPECS.md §6 in order (vacuous precondition → halt, unsatisfiable spec,
  tautological postcondition, redundant clauses, underspecified output, partial clauses), each
  through `search`, with minimal conflicting subsets, interchangeable/guard detection for redundant
  clauses, witness replay (`WITNESS_REPLAY_MISMATCH`), `FLOAT_ABSTRACTION` and
  `STRING_ABSTRACTION` notices.
- Where: `src/specaudit/engines/vacuity.py` (`audit_vacuity`, `CHECK_*`,
  `redundancy_check_name`, `partial_check_name`).
- Tests: `tests/test_vacuity.py` (including two Hypothesis brute-force differential suites over a
  bounded int domain; bounded-path tests run in a fresh interpreter).
- Decisions: ADR 0002, 0004, 0007, 0009, 0010.
- Known limits: the witness shown for a sequence spec can differ between runs in one process
  (ADR 0010 §1); encoder errors propagate (adapters validate specs when loading).

### F-011 Valid-input sampling  (status: done)
- What: deterministic valid inputs for dynamic mode: boundary values, Z3 boundary atoms from the
  preconditions and the implementation's branch tests, blocked Z3 enumeration with novelty and
  spread rounds, derandomized Hypothesis, Z3 top-up; every sample satisfies D and P.
- Where: `src/specaudit/engines/sampling.py` (`sample_inputs`, `MAX_SAMPLED_LENGTH`).
- Tests: `tests/test_sampling.py`.
- Decisions: ADR 0007, ADR 0010 §3 (bounded-only mode).
- Known limits: str/list specs are not minimised (10–100x slower); Z3 sources stop after 4
  UNKNOWN searches; SMT-LIB preconditions use Z3 sources only; narrow nonlinear real
  preconditions are slow (about 2 minutes for 200 samples of `2.5 < x < 3.0` on this host).

### F-012 Sandboxed execution runtime  (status: done)
- What: runs user functions in a separate worker process with per-call timeouts, memory/CPU
  limits, a watchdog for calls stuck in C code, per-input charging of crashes and stalls, "not
  run" outcomes, and cleanup of escaped child processes.
- Where: `src/specaudit/runtime/{base,sandbox,worker}.py` (`SubprocessExecutor`,
  `ExecutionJob`, `ExecOutcome`, `is_not_run`, `module_load_timeout`).
- Tests: `tests/test_sandbox.py`, `tests/test_sandbox_recovery.py` (real subprocesses).
- Decisions: ADR 0005, ADR 0010 §5–§6.
- Known limits: not a security boundary; process cleanup is Linux-only and best effort; three
  defensive paths (worker-internal error, watchdog thread start failure, a timer signal racing
  the end of a call) have no test.

### F-013 SMT-LIB2 adapter  (status: done)
- What: loads `.smt2`/`.smt` spec files (one or more function blocks) into `SpecIR`, with
  macro-expanded helpers, `push`/`pop` scoping, domain bounds and precise per-block errors.
- Where: `src/specaudit/adapters/smtlib_adapter.py` (`SmtLibAdapter`, `load_smtlib_source`);
  registered in `adapters/base.py`.
- Tests: `tests/test_smtlib_adapter.py` (including a Hypothesis differential test against Z3's
  own `define-fun` reading); fixtures `tests/fixtures/smt_*.smt2`.
- Decisions: ADR 0010 §7.
- Known limits: no datatypes, uninterpreted functions, `match` or recursive helpers; a domain-bound
  name cannot contain `;`; the RecursionError fallback has no test (no valid input reaches it).

### F-014 Engine 4 implementation verifier  (status: done)
- What: proves `∀x. D ∧ P ⇒ R ∧ Q(F(x))` symbolically for translatable bodies (two queries
  through `search`, minimised and replayed counterexamples); otherwise runs the implementation on
  sampled valid inputs (`VERIFIED_BOUNDED`, never `VERIFIED_PROVEN`).
- Where: `src/specaudit/engines/verifier.py` (`verify_implementation`).
- Tests: `tests/test_verifier.py` (bounded-path tests run in a fresh interpreter).
- Decisions: ADR 0004, 0007, 0009, 0010.
- Known limits: Z3's timeout is not a hard wall clock (one nlsat query overran 1 s by 57 s);
  string counterexamples are not steered towards readable text; the defensive fallback for an
  unexpected `Z3Exception` while building a query has no test.

### F-015 CI verdict reasons and string abstraction  (status: done)
- What: `AuditReport.failure_reasons` (CRITICAL findings, undecided hard-gate checks, unverified
  implementation, low MKS) with `passed = not failure_reasons`; `FindingKind.STRING_ABSTRACTION`
  emitted by Engines 1 and 4; `VerificationReport.samples_not_run`.
- Where: `src/specaudit/reporting/models.py`, `src/specaudit/ir/schema.py`
  (`uses_string_abstraction`), `src/specaudit/engines/{vacuity,verifier}.py`.
- Tests: `tests/test_reporting_models.py`, `tests/test_parser.py`, `tests/test_vacuity.py`,
  `tests/test_verifier.py`.
- Decisions: ADR 0009 (deviates from the literal SPECS.md §8.1 exit-code text in the direction of
  the §2 rule that UNKNOWN is never a pass).
- Also: `VerificationReport.samples_inconclusive`; `AuditConfig.exec_memory_mb` documented as an
  address-space limit; wall-clock timing assertions on pure CPU work moved to
  `time.process_time()` (the shared login node is CPU-throttled; wall time measured other jobs).

### Phase 2 gate (2026-12-11)
- Lead's full run after the workflow: 1891 passed, 2 failed in 973 s (CPU-throttled host). Both
  failures were fixed: a wall-clock budget in `tests/test_evaluator.py` now measures CPU time, and
  `tests/test_vacuity.py::test_a_quantified_str_spec_is_clean` now expects the new
  `STRING_ABSTRACTION` notice (ADR 0009). Both re-ran green; the full suite is re-run as part of the
  Phase 3 gate. `mypy --strict` (28 files) and `ruff check`/`ruff format --check` are clean.

### F-016 Deterministic AST mutant generator  (status: done)
- What: single-point mutants of a function body in a fixed order: arithmetic, relational,
  constant, branch, boolean and return operators (SPECS.md §6 Engine 2). Each mutant has a
  stable id, a one-line description, before/after snippets and a unified diff.
- Where: `src/specaudit/engines/mutants.py` (`generate_mutants`, `mutant_module_source`,
  `mutant_rebinding_source`, `GeneratedMutant`, `MutantSet`).
- How to use: `generate_mutants(fn_ast, spec.return_type, max_mutants=50)`.
- Tests: `tests/test_mutants.py` (33 tests, including doctests).
- Decisions: ADR 0002; ADR 0011 §3 (the rebinding form).
- Known limits:
  - Never mutated: the function's own defaults, annotations, decorators and docstring, and
    match patterns. Nested-function defaults *are* mutated, because they run in the body.
  - `RETURN` mutants are made only for the function's own `return`s.
  - `mutant_module_source` returns `ast.unparse` output, so comments and formatting are lost.

### F-017 Engine 2 mutation auditor  (status: done)
- What: classifies each mutant against the contract. In symbolic mode it uses two Z3 queries
  through `search()`: `EQUIVALENT` and `KILLED` are proofs, and `SURVIVED` has a minimised
  witness that is replayed. Otherwise it runs the mutants on sampled valid inputs in the sandbox:
  `SURVIVED`, `KILLED`, `UNKNOWN` or `UNDECIDED_OR_EQUIVALENT`. It computes
  `MKS = killed / (killed + survived)` and raises `WEAK_SPEC` with the top five survivors and their
  witnesses.
- Where: `src/specaudit/engines/mutation.py` (`audit_mutations`, `MUTANT_MAX_TIMEOUTS`,
  `QUERY_EQUIVALENCE`, `QUERY_SURVIVAL`) and `src/specaudit/engines/_common.py`, the helpers
  shared with Engines 1, 3 and 4.
- How to use: `audit_mutations(unit, AuditConfig(), SubprocessExecutor(config))`.
- Tests: `tests/test_mutation.py` (32 tests): the SPECS.md weak `withdraw` (low MKS, genuine
  minimal survivors) against the tight one (MKS 1.0), equivalent mutants, loops (dynamic), timeouts,
  not-run samples, float replay, quantified specs, unknown fallbacks, and the adversarial-review
  regressions listed in ADR 0011.
- Decisions: ADR 0002, 0004, 0007, 0010 §4, and ADR 0011 §1–§5.
- Known limits:
  - Python cross-checks of Real-abstracted `EQUIVALENT`/`KILLED` verdicts are sampling, not
    proof.
  - State kept outside the module's directory (site-packages) persists between sandbox jobs.
  - A float-heavy symbolic audit costs several seconds more, because it also samples.

### F-018 Engine 3 equivalence, implication, clustering  (status: done)
- What: compares two specs over shared input symbols. B's parameters are mapped onto A's by
  position, and both share one result.
  - The precondition query is `D ∧ (P_a ⊕ P_b)`; the postcondition query is
    `D ∧ P_a ∧ P_b ∧ (Q_a(r) ⊕ Q_b(r))`. Both always run.
  - A shared-domain check runs too. `EQUIVALENT` requires both queries UNSAT *and* `D`
    satisfiable.
  - Also provides `check_implication` and greedy clustering. Clusters are pairwise equivalent;
    when `domain_bounds` differ, every member is compared.
  - Produces one `DisambiguationQuestion` per pair of clusters.
  - Witnesses are minimised and replayed with the evaluator. `FLOAT_ABSTRACTION` and
    `STRING_ABSTRACTION` notices are added.
- Where: `src/specaudit/engines/equivalence.py` (`check_equivalence`, `check_implication`,
  `cluster_specs`, `QUERY_PRECONDITION`, `QUERY_POSTCONDITION`, `QUERY_SHARED_DOMAIN`).
- How to use: `check_equivalence(spec_a, spec_b, AuditConfig())`;
  `cluster_specs([spec, ...], AuditConfig())`.
- Tests: `tests/test_equivalence.py` (56 test functions). They include a Hypothesis brute-force
  differential suite over `x, y ∈ [-3, 3]`, capture and transitivity regressions, and disjoint
  domains. The bounded-retry path and quantified UNSAT/UNKNOWN cases run in a fresh interpreter.
- Decisions: ADR 0004, 0007, 0009, ADR 0010 §1 and §4, and ADR 0011 §6–§10.
- Known limits:
  - Greedy clustering treats `UNKNOWN` as "not equivalent", so equivalent specs can end up in
    separate clusters; such pairs are listed in `unknown_pairs`.
  - Pairs without a readable witness get no question.
  - Out-of-range `seq.nth` in SMT-LIB clauses is unspecified in Z3, so a disagreement can rest on
    it.

### F-019 Phase 3 runtime, solver and encoder refinements  (status: done)
- What:
  - The worker unloads the job directory's modules before every job, so sibling-module state does
    not leak between jobs.
  - `ExecutionJob.max_timeouts` lets a job stop after a number of timeouts, counted across resumed
    workers.
  - `check_minimized` rounds run under a deterministic `rlimit` (`MINIMIZE_RLIMIT`), so witnesses
    no longer depend on machine load.
  - The encoder picks quantifier-variable names that cannot capture free SMT-LIB symbols.
  - Fixed the `is_sorted` SMT-LIB fixture, whose guard read `xs[-1]`.
- Where: `src/specaudit/runtime/{base,worker,sandbox}.py`, `src/specaudit/solver.py`,
  `src/specaudit/ir/z3_encoder.py`, `tests/fixtures/smt_lists.smt2`.
- Tests: `tests/test_sandbox.py` (`test_sibling_modules_are_imported_afresh_for_every_job` and
  `test_max_timeouts_*`), `tests/test_solver.py::test_minimization_does_not_depend_on_machine_load`,
  `tests/test_z3_encoder.py::test_quantifier_variable_never_captures_*`, and
  `tests/test_smtlib_adapter.py` (`is_sorted` proofs). Each regression test failed on the old code,
  as reported by the fixer.
- Decisions: ADR 0011 §1, §2, §9 and §10.
- Known limits: with a very small `timeout_ms`, the timeout backstop can still end a minimisation
  round before the `rlimit`, and the minimised witness may then vary.

### F-020 Undecided mutants in the CI verdict  (status: done)
- What: `MutationReport.mks_lower_bound = killed / (killed + survived + unknown)`.
  `AuditReport.failure_reasons` fails the gate when `UNKNOWN` mutants could bring the score below
  `min_mks`. `MutantResult.reason` says why a mutant ran dynamically and why it is undecided.
- Where: `src/specaudit/reporting/models.py` and `src/specaudit/engines/mutation.py`
  (`_mutant_reason`).
- Tests: `tests/test_reporting_models.py` (lower bound, the parametrised gate cases, a single
  reason for a low score, the module doctests) and `tests/test_mutation.py` (`reason` assertions on
  the unknown and fallback tests).
- Decisions: ADR 0011 §5. This deviates from the literal SPECS.md §8.1 text, as ADR 0009 does.

### Phase 3 gate (2026-12-11)
- The Phase 3 workflow used 5 agents: 2 implementers, 2 adversarial reviewers and a fixer. The
  reviewers confirmed 10 findings, each with a repro they had run. The fixer fixed all 10 and
  added a regression test for each, which it reports failed on the old code. Its full run was
  2036 passed.
- Lead's independent run, after adding F-020: `uv run pytest -q --cov=specaudit` gave 2043 passed,
  0 failed, in 2174 s with coverage on, on the CPU-throttled host. Total coverage was 94%.
  `mypy --strict` (32 files), `ruff check src tests` and `ruff format --check src tests` are
  clean.
- Lead's check of the determinism fix: the reviewer's Engine 3 repro (`check_equivalence` on two
  `max` specs), run 4 times concurrently in fresh processes while the suite loaded the host, gave
  the same witness every time (`ys=[-26]`, `result=-25`). Before the fix, 5 runs gave 5 different
  witnesses.

### F-021 Benchmark schema, RLVR reward and runner  (status: done)
- What: the benchmark task and trap models, and `compute_rlvr_reward`, which implements
  SPECS.md §7.2 hardened against reward hacking (ADR 0012). It has:
  - the hard gate;
  - 0.20 implementation consistency;
  - 0.30 MKS term (lower bound over adjusted counts);
  - 0.20 precondition equivalence;
  - 0.30 or 0.15 postcondition credit, with exact `Fraction` arithmetic.

  The runner (`load_suite`, `evaluate_task`, `run_tasks`/`run_suite` with a spawn process pool,
  `score_candidates`) produces a `SuiteReport` with per-domain means, the gold pass rate, the trap
  catch rate and `failure_reasons`.
- Where: `src/specaudit/bench/{schema,reward,runner}.py`, `src/specaudit/bench/datasets/README.md`,
  and `adapters/python_adapter.implementation_from_source`.
- How to use: `compute_rlvr_reward(candidate_ir, gold_ir, reference_source)`;
  `run_suite("starter", evaluate_traps=True, jobs=4)`.
- Tests: `tests/test_reward_unit.py`, with inline tasks and a regression test for every Phase 4b
  reward-hacking finding (R1–R7).
- Decisions: ADR 0009, ADR 0011 §5, ADR 0012 (deviates from the literal SPECS.md §7.2 formula on
  purpose).
- Known limits (ADR 0012 §8):
  - A correct spec that Z3 can only prove equivalent by induction scores below 0.70.
  - One-input preconditions still score about 0.35–0.6.
  - The float cross-check is sampling.
  - Per-call sandbox limits are wall-clock.

### F-022 starter_25 benchmark dataset  (status: done)
- What: 25 hand-written tasks, 5 per domain (fintech, access control, scheduling, algorithms,
  data validation). Each has a natural-language requirement, a reference implementation, an exact
  gold spec, and 3 traps: one vacuous or tautological, one weak, one inequivalent.
- Coverage: 8 reference implementations are not symbolic, so dynamic mode is exercised.
  (Corrected on 2026-12-12: 6 of them use loops, fintech-05, access_control-02, scheduling-02,
  algorithms-01, algorithms-05 and data_validation-05. The other 2 fall back because of a list
  literal and a tuple assignment. The entry had said 8 use loops.)
- Validation by the authoring agents: every gold spec scores exactly 1.0; every vacuous or
  tautological trap is caught by the finding its kind names; every weak or inequivalent trap scores
  below 0.85.
- Where: `src/specaudit/bench/datasets/starter_25.jsonl`.
- Tests: `tests/test_bench_and_reward.py`, the SPECS.md §9 Phase 4 gate. Lead's run after the merge:
  12 passed (389 s).
- Decisions: ADR 0012 §9, which covers the dataset-review fixes F1–F4: two tasks replaced and three
  traps made realistic.
- Known limits:
  - Three gold specs multiply two variables (proration, pagination, resource split). They are
    decided well within the timeout here, but on a much slower machine a gold spec could lose its
    1.0.
  - The binary-search gold spec gets a non-gate `SOLVER_UNKNOWN` WARNING on
    `underspecified_output`.

### F-023 `fresh_process` test marker  (status: done)
- What: `@pytest.mark.fresh_process` runs a test in a child interpreter (`python -m pytest
  <node id>`). It is for tests that pin Z3 behaviour depending on earlier queries in the same
  process (ADR 0010 §1).
- Why: the Phase 4b full run failed once in `tests/test_search.py`. Running
  `tests/test_smtlib_adapter.py` before `tests/test_search.py` failed the 9 path-pinning tests
  every time: 9 failed, 191 passed (the lead reproduced this). With the marker, the same order
  gives 200 passed.
- Where: `tests/conftest.py`; 10 test functions in `tests/test_search.py` are marked, with their
  assertions unchanged.

### Phase 4 gate (2026-12-12)
- Phase 4a used 6 agents: the reward and runner implementer, plus one dataset author per domain.
  The lead merged the five parts into `starter_25.jsonl` (25 tasks, unique ids, 5 per domain).
  `uv run pytest tests/test_bench_and_reward.py -q` gave 12 passed (389 s).
- Phase 4b used 3 agents: a dataset reviewer, a reward-hacking reviewer and a fixer. The reviewers
  confirmed 13 findings. F1–F4 and R1–R7 were fixed, each with tests. R8 is kept as a known limit
  and R9 was rejected (ADR 0012). The fixer's full run gave 2150 passed on the re-run, after one
  intermittent failure in `tests/test_search.py` on the first run; F-023 fixes that.
- Lead's independent runs after F-023:
  - `uv run pytest -q --cov=specaudit`: 2150 passed in 635 s, total coverage 94%.
  - The full suite in reversed file order: 2150 passed in 437 s.
  - `tests/test_smtlib_adapter.py` followed by `tests/test_search.py`: 200 passed. With the isolation
    switched off the same order gives 9 failed, which reproduces the finding.
  - `mypy --strict` (35 files), `ruff check src tests` and `ruff format --check src tests` are
    clean.

### F-024 Application use cases  (status: done)
- What: the only module that composes the engines: `audit_unit`, `audit_paths`, `audit_source`,
  `diff_sources`, `diff_paths`, `verify_source`, `score_sources`, `disambiguate`. The CLI, the MCP
  server and library callers go through it.
- Where: `src/specaudit/api.py`; contract in ARCHITECTURE §4.7.
- Behaviour:
  - Load errors become CRITICAL `UNSUPPORTED_SPEC` findings in `AuditReport.errors`, and the
    functions that loaded are still audited (ADR 0013 §2).
  - `disambiguate` merges repeated clauses and rejects oversized candidates before Engines 1 and 3
    run.
- Tests: `tests/test_api.py` (60).

### F-025 Terminal reports  (status: done)
- What: rich renderings of audit, equivalence, disambiguation, suite and model-bench reports,
  including the verdict and its `failure_reasons`.
- Where: `src/specaudit/reporting/terminal.py` (`render_audit`, `render_equivalence`,
  `render_disambiguation`, `render_suite`, `render_model_bench`).
- Behaviour: values are cut to `MAX_VALUE_CHARS`. Integers too long for Python to print are shown
  as `<int with N decimal digits>`.
- Tests: `tests/test_terminal.py` (66).

### F-026 SARIF 2.1.0 export  (status: done)
- What: `to_sarif(report, base_path=…)` writes one run with:
  - one rule per `FindingKind`;
  - one result per finding (level, message with witness, physical location relative to
    `%SRCROOT%`, partial fingerprints).
- Where: `src/specaudit/reporting/sarif.py`.
- Behaviour: `tool.driver.informationUri` is the home page declared in the package metadata, and
  is left out when none is declared (none is today). ADR 0013 §9 explains why the earlier guessed
  URL was removed.
- Tests: `tests/test_sarif.py` (77). Logs are validated against the official schema in
  `tests/fixtures/sarif/`.

### F-027 Optional LLM spec generator  (status: done)
- What: `generator_for(model)` returns an `AnthropicGenerator` (`claude*`) or `OpenAIGenerator`
  (`gpt*`, `o1`/`o3`/`o4*`). Each draws `n` independent candidate specs with structured JSON
  output.
- Where: `src/specaudit/llm/generator.py`. The SDKs are imported lazily, so no other module loads
  them (tested).
- Behaviour:
  - The default model is `claude-opus-5-5`, with effort `high` and no sampling parameters.
  - Server-side refusal fallback is requested only for the models that document it
    (`SERVER_SIDE_FALLBACK_PREFIXES`).
  - A refusal, a truncation or unparsable output becomes an invalid sample. API errors raise
    `LLMUnavailableError`.
- Decisions: ADR 0013 §10–11.
- Tests: `tests/test_llm_generator.py` (198). They use fake clients, plus the real SDKs serialising
  requests to an in-process fake transport.
- Known limits: never run against the live Anthropic or OpenAI APIs. Sampling is not
  deterministic.

### F-028 CLI, examples and GitHub workflow example  (status: done)
- What: the Typer app `specaudit` with `audit`, `diff`, `disambiguate`, `bench` (incl. `--model`)
  and `mcp`. The `mcp` command needs `specaudit.mcp_server` (Phase 6) and exits 2 with a clear
  message without it.
- Where: `src/specaudit/cli.py`; `examples/withdraw.py`, `examples/weak_withdraw.py`,
  `examples/withdraw.smt2`; `.github/workflows/specaudit-example.yml`.
- Behaviour:
  - Exit codes: 0 passed, 1 gate failed, 2 usage, load, LLM or internal error (ADR 0013 §1).
  - `--output` picks the format from its suffix.
  - The JSON output carries `passed` and `failure_reasons`.
- Tests: `tests/test_cli_and_sarif.py` (83): the commands in-process, the installed console script
  as a subprocess, and the workflow's structure.
- Known limits: the workflow has never run on GitHub. Its action versions were checked against the
  actions' release pages on 2026-12-12.

### F-029 Phase 5 hardening  (status: done)
- Adversarial review: 13 findings were confirmed and fixed, each with a regression test:
  - text that cannot be encoded on non-UTF-8 output or a Latin-1 locale, and lone surrogates;
  - a symbolic-link loop when walking directories;
  - a FIFO named as input hanging the audit (now an `O_NONBLOCK` read of regular files only);
  - out-of-range `--timeout-ms`/`--seed`, and `--max-mutants 0`;
  - `--output` suffix inference;
  - a crash on integers too long to print;
  - LLM candidate size caps;
  - `bench --model` partial failure (exit 2 after the report);
  - internal errors exiting 2;
  - the workflow auditing `src/` instead of the examples.
- Lead review fixes:
  - the made-up SARIF `informationUri`;
  - the fallback parameters sent to every Claude model;
  - `[llm]` floors raised to the versions that were tested (`anthropic>=2.20.0`,
    `openai>=3.66.0`; the SPECS floors lack the APIs the generator uses);
  - outdated action versions, and a `pip install specaudit` instruction for a package that is not
    on PyPI.
- Decisions: ADR 0013.


### Phase 5 gate (2026-12-12)
- Phase 5 used 8 agents. Implementers built the API/terminal/SARIF, LLM and CLI/examples layers.
  An adversarial review followed (13 confirmed findings), then a fixer. The fixer reported 2617
  passed and 3 skipped.
- Lead's independent runs:
  - `uv run pytest -q --cov=specaudit` gave 2624 passed, 8 failed, 3 skipped (834 s), with total
    coverage 93%. The 8 failures were the lead's new test-first fallback tests. That run had
    imported `llm/generator.py` before the fix landed. After the fix,
    `tests/test_llm_generator.py`, `tests/test_sarif.py` and `tests/test_cli_and_sarif.py` gave
    355 passed and 3 skipped. The 3 skips wait for `specaudit.mcp_server` (Phase 6).
  - `uv run specaudit bench --evaluate-traps`, run from a directory outside the repository:
    25/25 gold specs scored 1.0 and 75/75 traps were caught. Verdict PASS, 82 s.
  - The CLI on the examples:
    - `audit examples/withdraw.py`: PASSED, exit 0, MKS 1.00 (8/8).
    - `audit examples/weak_withdraw.py`: FAILED, exit 1, MKS 0.12 with WEAK_SPEC and
      UNDERSPECIFIED_OUTPUT.
    - `audit examples --output ….sarif`: valid against the SARIF 2.1.0 schema, 4 results.
    - `diff examples/withdraw.py examples/withdraw.smt2`: equivalent, exit 0.
    - `diff` of `withdraw.py` against `weak_withdraw.py`: a POSTCONDITION_DISAGREEMENT with a
      witness, exit 1.
  - `mypy --strict` (40 files), `ruff check src tests` and `ruff format --check src tests` are
    clean.
- The full suite is run again in the Phase 6 final gate.

### F-030 MCP stdio server  (status: done)
- What: `specaudit mcp` serves four tools over stdio, as in SPECS.md §8.2: `audit_python_spec`,
  `diff_python_specs`, `verify_python_impl` and `score_spec_rlvr`.
  - Each returns a typed model with an `outputSchema`.
  - `audit_python_spec` adds `next_steps`. An agent iterates until `passed` is true and
    `next_steps` is empty.
- Where:
  - `src/specaudit/mcp_server.py` (`build_server`, `main`);
  - `src/specaudit/cancellation.py`;
  - `errors.OperationCancelled`;
  - cancellation hooks in `solver.py`, `runtime/sandbox.py` and `api.py`.
- How to use: `claude mcp add --transport stdio --scope project specaudit -- specaudit mcp` (see
  the README).
- Behaviour:
  - Arguments are strict and taken verbatim.
  - Errors are `isError` results that name the argument.
  - One call runs at a time, because Z3 is not thread-safe.
  - A cancelled or abandoned call interrupts Z3 and kills its sandbox worker.
  - Unreadable stdio requests get a JSON-RPC error.
  - stdout carries only the protocol.
- Tests: `tests/test_mcp_server.py`. It uses a real in-memory MCP client, plus real stdio
  subprocesses for initialize, list, call, cancellation, disconnect and malformed requests.
- Decisions: ADR 0015 (amends ADR 0006: `mcp>=1.26.0`).
- Known limits:
  - The mcp 1.x path was checked by hand only (1.10.0–1.26.0).
  - Cancellation is untested on 1.x.
  - The strict-argument patch relies on SDK internals.
  - The server was not driven from an interactive Claude Code session. `claude mcp add` wrote
    the documented `.mcp.json`, but the server was not approved there.

### F-031 Seeded sampler replaces Hypothesis  (status: done)
- What: the sampler's pseudo-random source is a `random.Random` seeded only from
  `AuditConfig.random_seed`. Samples, and so dynamic verdicts, no longer depend on unrelated
  imported modules. `--seed` now affects them, and nothing is written to the working directory.
- Why: Hypothesis 6.171.0 mixes literals from every local module in `sys.modules` into its draws,
  even with `derandomize=True`.
  - The MCP review showed `VERIFIED_BOUNDED` turning into `VIOLATED x=777` after an unrelated
    import.
  - The lead reproduced the mechanism outside SpecAudit with a module defining 7331.
- Where: `src/specaudit/engines/sampling.py`. `hypothesis` moved from the core dependencies to the
  `dev` group, since the tests still use it.
- Tests: `tests/test_sampling.py`, which includes the unrelated-import regression test run in a
  subprocess.
- Decisions: ADR 0014. This deviates from SPECS.md §2/§6, which name Hypothesis.
- Checked: in a fresh isolated environment with no dev group and no `[llm]` extra (Hypothesis not
  installed), `specaudit audit examples/withdraw.py examples/weak_withdraw.py` produced the expected
  verdicts.

### F-032 Phase 6 completeness fixes  (status: done)
- The critic reported 14 gaps against SPECS.md and the docs, and the MCP review reported 9
  findings. Code fixes, each with tests:
  - SARIF load errors use the `UNSUPPORTED_SPEC` rule, so there is no rule outside `FindingKind`.
  - `audit` reports a missing path as a CRITICAL finding and still audits the other paths.
  - `cluster_specs(specs)` works with a default config.
  - `Witness.not_returned` separates a raising call from a returned `"raises"` string.
  - All CLI output goes through `reporting/terminal.py`, checked by an AST test.
  - The LLM install hint no longer points to PyPI.
  - `next_steps` wording is clearer.
  - SYMBOLIC_FALLBACK no longer claims samples ran when none did.
- Documented without a code change (ADR 0015 §9):
  - `@spec_meta` takes keyword arguments only.
  - The SMT-LIB2 adapter reads only SpecAudit's convention, not raw Dafny/Verus/Lean output.
- Lead follow-ups:
  - `mcp>=1.26.0`.
  - Hypothesis moved to the dev group.
  - The example workflow installs only the core (`uv sync --no-dev`).
  - The SMT-LIB2 adapter docstring no longer claims interop.
  - ARCHITECTURE updated (module map, §3.5, §4.6, §4.8, §5).
  - ADRs 0014 and 0015.

### F-033 README, CHANGELOG and usage guide  (status: done)
- What: `README.md` covers:
  - what SpecAudit is and the three failure modes it catches;
  - installing from a checkout;
  - a quickstart with real output;
  - the contract syntax, the SMT-LIB2 convention and the CLI reference with exit codes;
  - the engine tables;
  - the GitHub workflow, MCP setup, RLVR reward and benchmark;
  - security, determinism and development.

  `CHANGELOG.md` (Keep a Changelog, 0.1.0, unreleased) and `docs/USAGE.md` (the longer API and
  runtime-check walkthroughs) are also new.
- Checked: the docs agent ran:
  - the quickstart commands;
  - `pip install -e '.[llm]'` in a fresh venv;
  - `claude mcp add … --scope project` in a scratch directory, which wrote the documented
    `.mcp.json`;
  - the benchmark commands.

  The commands were checked against the official Claude Code MCP docs.
- Known limits:
  - No Cursor configuration is documented (its format was not verified).
  - LLM commands were checked only without credentials (exit 2).


### Phase 6 gate and SPECS.md §9 final gate (2026-12-12)
- Phase 6 used 6 agents:
  - implementers for the MCP server and the README/CHANGELOG/USAGE;
  - three reviewers in parallel: a final-gate and coverage agent, a SPECS.md completeness critic
    (14 gaps) and an adversarial MCP review (9 findings, 2 major);
  - a fixer. The fixer reported 2727 passed, 94.66% coverage and a green gate.
- Lead's review and changes after the workflow:
  - reproduced the Hypothesis root cause independently;
  - checked the new sampler;
  - `mcp>=1.26.0`; Hypothesis moved to the dev group;
  - the workflow installs only the core (`uv sync --no-dev`);
  - SMT-LIB2 adapter docstring;
  - ADRs 0014 and 0015, ARCHITECTURE, this ledger and CHANGELOG requirements;
  - a core-only run in a fresh isolated environment (no Hypothesis, no `[llm]`, no pytest), which
    gave the expected verdicts.
- Lead's final gate on the final code. After these runs started, only docs, CHANGELOG, README and
  one docstring changed. The docstring's module was re-checked: `tests/test_smtlib_adapter.py`
  179 passed, with mypy and ruff clean.
  - `uv run pytest --cov=specaudit`: **2727 passed, 0 failed, 0 skipped** in 811 s. Total
    coverage **93%** (10706 statements, 536 missed).
  - `uv run mypy src/specaudit`: no issues in 42 source files.
  - `uv run ruff check src tests`: all checks passed. `ruff format --check src tests`: 73 files
    already formatted.
  - `uv run specaudit bench --evaluate-traps`: 25/25 gold specs scored 1.0, 75/75 traps caught,
    verdict PASS, 80 s.

### F-034 Post-Phase-6 review fixes  (status: done)
- What: an independent adversarial review of the code the Phase 6 fixer changed. It covered
  four areas: cancellation, sampler and engines, CLI output, and MCP end to end. Each area had
  a verifier that re-ran every finding in fresh processes.
  - 16 findings; 15 confirmed and fixed; CANCEL-3 refuted (see ADR 0016).
  - Major findings:
    - SAMP-1: the sampler never reached 64-bit-domain integer magnitudes from 2^17 to 2^48, so
      planted overflow bugs at 24 and 32 bits were missed.
    - CANCEL-1: a cancelled MCP call held the engine for as long as its Python clause checks
      took: 51 s in the reproduction, minutes in bad cases.
    - CANCEL-5: a failed call's Z3 terms were freed on another thread while the next call built
      terms, which corrupted the heap; the end-to-end probe segfaulted.
- Where: ir/evaluator.py, solver.py (`_Z3Interrupter`), api.py, mcp_server.py, cancellation.py,
  errors.py (`OutputClosedError`), cli.py, reporting/terminal.py (`StdoutWatch`,
  `_StdoutConsole`), engines/sampling.py, engines/mutation.py.
- Tests: every fix began with a regression test that fails without it:
  - test_cancellation.py: 10 new tests;
  - test_mcp_server.py: queued-call starvation, Z3 objects freed in the lock, non-string or
    integer ids, a call cancelled during the output checks and after its work;
  - test_sampling.py: byte-size coverage, a bug at one byte size, tiny floats, an out-of-range
    `default_int_bound`;
  - test_mutation.py: honest `SYMBOLIC_FALLBACK`;
  - test_cli_errors.py: EACCES, ENAMETOOLONG, unreadable paths, closed pipe for 7 commands, no
    stdout, C-locale surrogateescape.
- Changed existing test: test_without_the_lock_the_sdk_would_overlap_calls also sets
  `_TOOL_THREADS = 2`. The new limiter serialises calls on its own, so both mechanisms must be
  removed to show that the SDK alone overlaps calls. The assertion is unchanged.
- Decisions: ADR 0016 amends ADR 0013 §1/§5, ADR 0014 and ADR 0015 §5/§6/§8.
- Lead's re-checks on the final code, in fresh processes:
  - **SAMP-1:** the reviewer's c05 to c08 programs are VIOLATED with seeds 42 and 3. Seed 3 was
    not among the fixer's seeds.
  - **Earlier planted bugs:** all 15 b-series programs and c01/c02 are still VIOLATED, so the
    distribution change caused no regression.
  - **CANCEL-1:** over stdio, the next call is answered 0.1 s after the cancel (was 51.4 s), and
    the server exits 0.4 s after EOF (was 50.2 s).
  - **CANCEL-5:** the verifier's end-to-end stress probe (v5d) ran 40 rounds on the final code
    with exit 0 and no bad rounds. It segfaulted (exit 139) before the fix.
- Gate on the final code: `uv run pytest --cov=specaudit` ran at the same time as `specaudit bench
  --evaluate-traps`, because the one unexplained failure below happened under that load.
  - Tests: **2780 passed, 0 failed** in 920 s.
  - Coverage: **95%** total (10927 statements, 461 missed). mcp_server 96%, cli 99%, api 98%,
    sampling 94%, solver 92%.
  - mypy: no issues in 42 source files. ruff check: clean. ruff format: 74 files formatted.
  - Bench: 25/25 gold specs scored 1.0, 75/75 traps caught, PASS, 88.5 s.
- Known limits / follow-up:
  - One unexplained failure, not reproduced since.
    - **What happened:** `test_the_random_seed_drives_the_generated_inputs` failed once in the
      fixer's first full run on a near-final tree, which ran at the same time as the bench. Two
      same-seed draws in one process differed in a Z3-produced sample.
    - **Since then:** it did not recur in the fixer's 5 later runs, in the lead's 30-spec
      in-process perturbation probe, or in this gate.
    - **Cause:** not confirmed. It may have been an intermediate version of the interrupter.
  - `StdoutWatch` relies on how Click and Rich handle a broken pipe, which is a heuristic.
  - Documented sampler limits remain: strings are printable ASCII only, lists have at most 8
    elements.

### F-035 Ground-truth bug hunt fixes  (status: done)
- What: a bug hunt in five areas checked verdicts against real Python execution or brute force.
  It covered clause semantics, Engine 4, Engines 1 and 3 with SMT-LIB2, Engine 2 with the reward
  and the bench, and the adapter, sandbox and API. Each area had an adversarial verifier.
  - Hunt results: 23 findings confirmed and 4 refuted. The manual writer found 8 more, for 31
    items in total.
  - Unsound passes fixed: the analysed or executed code differed from the code Python runs (a
    `global` rebind, dedented string literals, a double-decoded encoding declaration, module
    metaprogramming, a bare-annotation local), contracts were silently dropped (methods,
    conditional defs, decorator variables), sandbox-only crashes inflated the MKS (stub streams,
    the module missing from `sys.modules`), `float(name)` skipped Python's rounding, SMT-LIB2
    helper inlining dropped `to_real`/`to_int`, and a float proof in exact reals passed while it
    was false in IEEE floats.
  - Fixing: four fixer lanes on disjoint files, then an independent re-verifier that re-ran
    every reproduction (33 of 35 checks fixed, 6 regressions found), then a follow-up fixer.
- Where:
  - **New behaviour:** Engine 4 cross-checks every proof by execution (`PROOF_CONTRADICTED`,
    `PROOF_UNCHECKED`, `cross_check_samples`); contracts that are not audited give a CRITICAL
    `UNSUPPORTED_SPEC`.
  - **Front end:** module_scope dynamic-code screen and decorator resolution; z3_encoder list
    aliasing and int-to-float overflow.
  - **Sandbox:** the worker loads modules with importlib (package layout, real streams, isolation
    from user code).
  - **SMT-LIB2:** the adapter keeps Z3's conversions and re-validates each clause against Z3's
    parse.
  - **Smaller items:** solver model_value fixpoint and length-atom rewrite; score_texts, agree and
    counted; escape_controls; the bench layout; config bounds; `py.typed`.
- Tests: every fix began with a regression test that failed for the reported reason.
- Changed existing tests (each explained in the fixers' reports):
  - test_parser builtin `float(x)`: the CS-1 change.
  - test_python_adapter units: methods and nested contracts are now errors.
  - test_z3_encoder: aliasing and float overflow.
  - test_vacuity, test_mutation, test_reporting_models, test_mcp_server, test_smtlib_adapter:
    message grammar and score digits.
  - test_api and test_cli_errors: `AuditReport.files`.
  - test_sarif: the two new kinds.
  - test_sandbox_fidelity: bare sibling imports in packages work.
  - test_parser: a quantifier variable may share a module constant's name.
  - test_bench_and_reward: the slow marker moved to each test.
  - test_cancellation, by the lead: the score and diff "cancel after the last query" tests
    counted the queries of a first run and cancelled a second run after as many. Under load a
    time limit changed the path, and the cancellation never fired; this failed once in the
    fixers' gate. Both tests now cancel right after the real computation returns, so only the
    use case's final check can see the cancellation. Both were confirmed to fail with that check
    disabled.
- Decisions: ADR 0017, which amends ADR 0004, 0005 (runpy), 0012, 0013 and 0016. The CLAUDE.md
  hard-rule wording now names the importlib loader instead of `runpy.run_path`.
- Lead's checks on the final code, in fresh processes:
  - **Reproductions:** split.py (float proof), mixed.py (method contract), global_rebind2,
    latin1, tab_continuation, dedent_case, mks_float and inflate/target2 all pass no longer;
    each fails for the right reason.
  - **SMT-LIB2:** twice_floor .py vs .smt2 is INEQUIVALENT with a witness.
  - **No false alarms:** an ordinary module (dataclass with methods, nested helper, foreign
    decorator, no stray contracts) passes.
- Gate on the final code (full suite run at the same time as the bench):
  - Tests: **3014 passed, 0 failed** in 1043 s. Coverage **94%** (12603 statements, 630 missed).
  - mypy: clean (42 files). ruff check: clean. ruff format: 75 files formatted.
  - `specaudit bench --evaluate-traps`: 25/25 gold, 75/75 traps, PASS, 90.3 s.
- Known limits / follow-up (ADR 0017 Consequences):
  - The dynamic-code screen does not see self-imports or rebinding by imported modules; the
    cross-check covers those only on sampled inputs.
  - Aliasing between list parameters of different element types is not modelled.
  - Only int-to-float overflow is modelled.
  - Namespace packages load as plain directories.
  - Builtins rebound by user code are shared with later jobs of the same worker.
  - A non-trivial length precondition can still make the tautology check UNKNOWN.
  - About +0.35 s of audit time per proved function.
  - A proof whose module cannot be imported in the sandbox stands, with a `PROOF_UNCHECKED` note.

### F-036 User manual  (status: done)
- What: docs/MANUAL.md, about 3,350 lines. It covers:
  - motivation, with a runnable example of each failure mode;
  - core concepts;
  - install and a tutorial that takes a weak contract from MKS 0.10 to 1.00;
  - nine use cases: AI-written contract review, GitHub Actions with SARIF, the Claude Code MCP
    loop, intent drift with diff, disambiguate, the RLVR reward and benchmark, SMT-LIB2, runtime
    checks, the Python API;
  - writing good contracts;
  - reading a report (every FindingKind);
  - the command and configuration reference, limits, and troubleshooting.
- How it was made: written from real runs, then fact-checked by an independent agent that re-ran
  everything (23 corrections). After the F-035 fixes, every example was re-run on the final tree
  and the manual, README, USAGE and CHANGELOG were updated.
- Not verified: live LLM calls (no API keys); the GitHub workflow on GitHub; registering the
  server inside an interactive Claude Code session.
- Coverage check (2026-12-18), on the question "does the manual contain all the examples and use
  cases?":
  - **Method:** an inventory of every shipped example, every README/USAGE example, every SPECS.md
    use case and the public surface (CLI, MCP tools, API, `AuditConfig`, FindingKinds), plus an
    independent completeness critic.
  - **Use cases:** all were already covered.
  - **Gaps found:**
    - `examples/weak_withdraw.py` and the two `diff`s the shipped examples exist for.
    - Auditing a directory; the benchmark tasks as worked examples (the only access-control and
      scheduling examples).
    - MCP clients other than Claude Code.
    - Clause-string reward APIs (`compute_rlvr_reward`, `score_candidates`), a stub gold, the
      custom-suite rules, the bench and disambiguate JSON fields, and suite files from Python.
    - The API's exceptions and `origin`/`executor` parameters, `to_sarif`/`render_audit`/
      `generator_for`, the optional-import idiom, and the workflow without code scanning.
  - **Added:** section 4.3, "The shipped examples", and additions to 3.1, 5.2, 5.3, 5.5, 5.6,
    5.9, 6.2, 8.5 and 11.
  - **Verification:** every new code block was extracted from the final manual and run, and every
    new console block matches a fresh run (`...` marks elisions). An independent fact-check
    re-ran section 4.3 and found 4 errors and 2 nits, all fixed. The worst was the example file
    `token.py`, which shadowed the standard library's `token` module and broke Python in that
    directory; it is now `token_check.py`.
  - **Other docs:** README's `@invariant` row and USAGE's `max_mutants=0` row were corrected to
    match the code.
  - **Not verified:** Cursor's MCP configuration (its documentation URL redirects to another
    site, so the manual names no Cursor file path); Claude Desktop (format from
    modelcontextprotocol.io, not run).
  - **Observed, not changed:** a verdict's failure reason names the function but not its file,
    which is ambiguous when several audited files define functions of the same name (the
    manual explains how to tell them apart).

### F-037 Rename SpecAudit → Custodes  (status: done)
- What: the project's one name is now Custodes. The PyPI distribution, the import package and
  the command are `custodes` (ADR 0018). `specaudit` on PyPI belongs to an unrelated project;
  `custodes` was free on 2026-12-20.
- Where:
  - `src/specaudit/` moved to `src/custodes/`. `SpecAuditError` is now `CustodesError`, and
    `SPECAUDIT_*` environment variables are `CUSTODES_*`.
  - The SARIF fingerprint key and property bag, the SMT-LIB2 `:custodes-*` attributes, the
    sandbox module name `__custodes_target__`, the MCP server name and the example workflow
    file (`custodes-example.yml`) are renamed too.
  - All living documents use the new name. The module-alias example is `import custodes as cu`.
- How: a scripted, ordered replacement over 86 files, run from a backup. History was skipped:
  SPECS.md, ADRs 0001 to 0017 and the ledger before this entry. SPECS.md and this ledger have a
  name note at the top, and ADR 0018 maps the names. Comment columns that moved by one character
  were realigned. Then `uv lock`, ruff (import order) and mypy.
- Found by the release review and fixed:
  - a broken README anchor (`#claude-code-mcp-server`);
  - a test needle (`set-info :spec`) that matched only the old attribute name;
  - stale `sa` aliases in source docstrings;
  - two misaligned SMT-LIB2 comments.
- Side effect, kept and documented (ADR 0018, Consequences): the sampler's random-source label
  contains the name, so dynamic checks draw different inputs for the same seed than before. One
  manual example changed (section 9: 2 of 50 cross-check samples, was 1).
- Tests: the full suite; see F-040 for the run.

### F-038 Open-source distribution  (status: done)
- What: Custodes is ready to publish as an open-source package. It has PyPI metadata (Apache-2.0,
  author Ali Alavi), a LICENSE, CITATION.cff, CONTRIBUTING, SECURITY, CODE_OF_CONDUCT, issue
  forms and a PR template, CI and release workflows, Dependabot, and a reusable GitHub Action.
- Where:
  - `pyproject.toml`: the version and README are dynamic. The version is read from
    `custodes.__version__`. `hatch-fancy-pypi-readme` makes the README's relative links
    absolute for PyPI. `[tool.uv] cache-keys` makes uv rebuild after a version bump.
  - `action.yml`: inputs `paths`, `args`, `sarif-file`, `upload-sarif`, `category`,
    `python-version`, `version`; outputs `exit-code` and `sarif-file`. setup-uv runs with
    `UV_NO_MODIFY_PATH`, so the caller's `PATH` is left alone.
  - `.github/workflows/ci.yml` runs lint, mypy, the suite on 3.11 to 3.15 (coverage gate on
    3.11), build and smoke, and the action. `release.yml` publishes to PyPI with trusted
    publishing and creates the GitHub release. `dependabot.yml` covers actions and uv.
  - Every action is pinned to a commit SHA.
  - The `.gitignore` covers `.claude/`, `CLAUDE.local.md`, Slurm logs, env files and editors.
- How to use: `pip install custodes`; `uses: saliAlavi/custodes@v0.1.0`. The release steps are
  in CONTRIBUTING.md.
- Tests:
  - `tests/test_packaging.py` checks version consistency in the metadata, citation, plugin, MCP
    pin, changelog and every versioned document. It also checks the license, the URLs, and that
    the skill's tool table and finding kinds are complete.
  - `tests/test_github_action.py` runs the audit step for real, and checks that the caller's
    PATH is left alone and that the category input is passed through.
  - `tests/test_cli_and_sarif.py` checks that the pins agree across files and that the documented
    workflow copies match the file.
- Checks: `uv build`; `twine check --strict` passed. The README for PyPI has no relative links
  left. check-wheel-contents was clean. actionlint (with shellcheck) found nothing. zizmor
  reported 2 low "self-repository" notes, kept (ADR 0018). check-jsonschema passed for
  dependabot, the workflows, the action, the issue forms and CITATION.cff, and cffconvert
  validated CITATION.cff. The action's install step was run locally with real uv and uv off
  PATH, and its audit step under the tests.
- Release review (2026-12-20): 4 adversarial reviewers, then verifiers. 27 findings: 26
  confirmed and fixed, 1 refuted (it was already fixed). Among the fixes:
  - the action's fixed SARIF category (a second upload in one job would abort);
  - `actions: read` for private repositories;
  - the stale `[llm]` install hint (amends ADR 0015 decision 8);
  - ADR claims about setup-uv and Dependabot;
  - the uv rebuild after a version bump;
  - an exact-version literal in a test, now a format check (test_packaging ties the version
    to every place).

  Docs replay: 65 console blocks re-run, 7 mismatches:
  - 1 from the sampler label, fixed;
  - 4 older listings that were cut without `...` or lost indentation inside a list, fixed;
  - 2 that failed only a strict reading of the README's `...` convention, which the README now
    states.

  Two older inaccuracies were also fixed: file labels inside the "in full" shipping blocks,
  and the unshown line of `codes.py`.
- Not verified: no workflow or the action has run on GitHub (the repository is not pushed). PyPI
  installs (`pip install custodes`, `uvx custodes`) do not work until v0.1.0 is published. macOS
  is untested.
- Decisions: ADR 0018.

### F-039 Claude Code plugin  (status: done)
- What: a Claude Code marketplace (`.claude-plugin/marketplace.json`) with one plugin,
  `plugins/custodes`. The plugin starts the MCP server with `uvx --from custodes==0.1.0
  custodes mcp` and provides the `audit-specs` skill with a findings reference.
- How to use: `/plugin marketplace add saliAlavi/custodes`, then
  `/plugin install custodes@custodes`.
- Tests:
  - `tests/test_packaging.py`: the skill name and description limits, the tool table against
    `mcp_server.TOOL_NAMES`, every FindingKind in findings.md, and the version pins (also the
    skill's CLI fallback).
  - With Claude Code 2.1.353: `claude plugin validate --strict` passed for the plugin and the
    marketplace. `marketplace add` and `install` from a local copy worked, in an isolated
    `CLAUDE_CONFIG_DIR`.
  - The plugin's exact server command, with a local wheel in place of PyPI, served the four
    tools to the MCP SDK client and passed the withdraw audit.
- Release review fixes to the skill:
  - narrowing the inputs (`@requires`, `domain_bounds`) to escape a witness now counts as
    weakening, and bounds must be reported;
  - audit again after fixing a counterexample, before acting on survivors;
  - exact exit-code rules (WEAK_SPEC and IMPL_UNVERIFIED fail the gate);
  - the timeout can only be raised through the CLI;
  - the trigger is scoped to Custodes contracts;
  - the CLI fallback is pinned.
- Not verified: installing from GitHub, and a live Claude Code session in which the model uses
  the skill and tools. The plugin has no icon (ICON_MISSING, which matters only for directory
  listings).

### F-040 Same behaviour on Python 3.11 to 3.15  (status: done)
- What: the first full runs on Python 3.12 to 3.15 (3,031 to 3,033 of 3,034 tests passed per
  version) found two behaviours that changed with the Python version. Both are now
  fixed in the code.
  - On 3.13+, `reprlib` prints an integer too long to convert itself, with a memory address. A
    `ContractViolation` message is now `<int with about N digits>` on every version
    (`contracts._show` checks the integer first).
  - On 3.14+, `json` reads nesting far deeper than the recursion limit and reports an unclosed
    record differently. `parse_suite` now refuses a record nested more than
    `MAX_RECORD_NESTING = 64` levels before decoding it, with the same message on every version.
    A valid task needs 5 levels, so only the message of an already invalid record changes.
- Also fixed:
  - Two linear-time encoder tests checked a fixed 3 s CPU budget. That budget measures the host
    and the coverage tracer, which made it fail under coverage on 3.11 (3.07 and 3.39 s). The
    tests now check that doubling the input at most triples the CPU time, with GC paused:
    about 2x is linear, 4x quadratic. The measured scaling is 0.40 / 0.80 / 1.59 s.
  - The SMT-LIB2 test needle from F-037.
- Tests: `test_violation_message_survives_an_int_too_large_to_print` (now exact),
  `test_the_nesting_limit_is_the_same_on_every_python` and
  `test_brackets_inside_strings_do_not_count_as_nesting`, which fail without the fix. The
  targeted tests pass on 3.13, 3.14 and 3.15. Full suite on 2026-12-20, on the tree with F-041:
  3,043 passed on each of Python 3.11 (coverage 93.81%, gate 85%), 3.12, 3.13, 3.14 and 3.15.
- Observed, not changed: `mypy` reports 3 errors in `tests/test_z3_encoder.py` (lines 590, 595
  and 2215, older than this work). CI type-checks `src/custodes` only, which is clean.

### F-041 SMT-LIB parsing stays out of Z3's main context  (status: done)
- What: samples and witnesses no longer depend on the SMT-LIB files loaded earlier in the same
  process (a directory audit, an MCP session, a test run). Verdicts were never affected.
- Found by: the full suite on Python 3.11 with coverage. `test_the_random_seed_drives_the_generated_inputs`
  failed once; two same-seed draws differed from the 31st input on. It failed again in 2 of 3
  diagnostic full-suite runs and in 0 of 1 run of `tests/test_sampling.py` alone.
- Cause (ADR 0019):
  - Z3 5.5.0 keeps the `define-fun` helpers and `:named` names that `parse_smt2_string` reads in
    the parsing context, and `translate` copies them into the target context.
  - The adapter's load-time check parsed every block in the main context. Every query is built
    there and translated into a fresh context, so each later query carried all the definitions
    loaded so far.
  - For string and sequence queries, Z3 then returned other models. In the failing runs, every
    satisfiable sampler query had the same 18 foreign model-converter entries.
  - Queries that use the same names still got models that satisfy them (checked).
- Diagnosis steps that did not reproduce it: main-context term churn, a concurrent global-seed
  change, leftover global seeds, 176 repeated draws, heap shifts between draws, and a timer that
  had just fired. A probe query over integers only never showed the definitions.
- Fix: `_check_with_z3` parses in a private `z3.Context()`. `_check_meaning` translates each
  encoded clause into that context and compares there; nothing is translated out of it. The
  adapter tests' Z3 oracle (`z3_reading`) does the same.
- Evidence about ADR 0010: the 12 `fresh_process` tests of `tests/test_search.py`, run in one
  process:
  - after the fixtures had been parsed in the main context (the old behaviour): 9 failed;
  - after audits of the fixtures with the fix: all passed.
- Tests: two tests, each run in a fresh interpreter. Both failed before the fix and pass after it:
  - `test_loading_leaves_no_definitions_in_z3s_main_context`: a later string query's model holds
    only `s`, `x` and `y`;
  - `test_loading_smtlib_files_does_not_change_the_inputs_sampled_afterwards`.

  Locally, `tests/test_smtlib_adapter.py`, `tests/test_sampling.py` and `tests/test_solver.py`
  passed (413). The full suite passed on Python 3.11 to 3.15 (F-040). Two more 3.11 runs also
  passed 3,043 tests each:
  - with the `fresh_process` marker off, so the marked tests ran in one process in suite order;
  - with a probe after every test. It found no foreign definitions in a new context at any
    point; the sampler's queries had none, and its two same-seed draws were equal.
- Cost: one Z3 context per parsed block, about 0.4 ms (loading `smt_lists.smt2` takes 17 ms).
- Known limits:
  - A `:named` inside a single SMT-LIB clause, possible only in a `SpecIR` its caller builds, would
    still be parsed in the main context and store its name there (ADR 0019 §2).
  - The `fresh_process` markers and `bench --jobs` fresh interpreters are kept as a precaution.
  - The tree of the full-suite runs predates the last wording edits in docstrings and documents.
    Those files were checked afterwards with ruff, mypy, `tests/test_packaging.py`,
    `tests/test_search.py` and the docs-copy tests.

### F-042 License: MITNC-1.0  (status: removed)
- What: Custodes is licensed under the MIT + NO CLAUDE License 1.0 (`LicenseRef-MITNC-1.0`)
  instead of Apache-2.0, by the author's decision of 2026-12-20. It gives MIT-style terms to
  everyone except the Excluded Parties of its section 2 (Anthropic, PBC and the parties tied to
  it), with the obligations of its sections 1 and 2 on everyone else. It is source-available and
  not OSI-approved. This amends the license part of F-038.
- Where:
  - `LICENSE`: the published text, with the author as copyright holder.
  - `pyproject.toml`: `license = "LicenseRef-MITNC-1.0"`.
  - `CITATION.cff`: `license-url` replaces `license`.
  - `plugins/custodes/.claude-plugin/plugin.json`.
  - README: the badge, the BibTeX entry and the License section, which also names the
    third-party files that keep their own terms (`CODE_OF_CONDUCT.md`, the vendored SARIF schema).
  - The manual's file table, the plugin README, ARCHITECTURE and the CHANGELOG.
  - CONTRIBUTING: contributions are accepted under the project's license.
  - A license note at the top of SPECS.md.
- Tests: `tests/test_packaging.py`.
  - `LICENSE` matches the published text byte for byte once the copyright line is restored
    (SHA-256).
  - The installed metadata gives the expression and the license file, and no license classifier.
  - `CITATION.cff` has `license-url` and no `license`.
  - The plugin manifest agrees with `pyproject.toml`.
  - The README states the license and names the third-party files.
  - The new and changed tests failed before the change (5 of 14). After it,
    `tests/test_packaging.py`, `tests/test_cli_and_sarif.py` and `tests/test_github_action.py`
    passed (112).
- Checks:
  - ruff and `mypy src/custodes` are clean.
  - `uv build` and `twine check --strict` passed. The wheel has
    `License-Expression: LicenseRef-MITNC-1.0` and `dist-info/licenses/LICENSE`, and the sdist
    has `LICENSE`.
  - The PyPI description has no relative links left.
  - cffconvert validated `CITATION.cff`. It rejects `license: LicenseRef-MITNC-1.0`, which is
    why the file uses `license-url`.
  - `claude plugin validate --strict` passed for the plugin and the marketplace.
- Decisions: ADR 0020.
- Known limits / follow-up:
  - The full suite was not re-run: no file under `src/` changed.
  - The repository's summaries paraphrase the license. Where they differ, `LICENSE` governs.
    Nothing here is legal advice.
  - Open, for the author to decide:
    - the `[llm]` extra's default provider is Anthropic;
    - the plugin is for Claude Code.
    Section 2(c) bears on both: it forbids knowingly providing the Work to an Excluded Party, and
    leaves independent users free to use tools of their choice for their own non-Anthropic
    purposes. Neither was changed (ADR 0020 §6).
- Status change (2026-12-20): removed. F-046 replaced MITNC-1.0 with the Apache License 2.0
  (ADR 0023), which excludes no one, so the open question above no longer applies.

### F-043 User manual: a guide with runnable examples, and a chapter on AI coding agents  (status: done)
- What: the owner found the manual "very hard to understand", with no clear use cases, and asked
  for a guide that motivates each feature with clear examples and explains how to use Custodes
  with agents and AI coders such as Claude Code. `docs/MANUAL.md` is now a 12-chapter guide in
  which each feature starts from a situation and a small example. Chapter 6 covers agents: why
  an agent's contracts need checking, the Claude Code setup (package, project instructions,
  plugin), the agent's audit loop, what to ask and how to check the result, a hook that audits
  every edited file, other agents, reviewing an agent's pull request, and catching an agent that
  changes the contract instead of the code. The old manual's full content moved, renumbered, to
  `docs/REFERENCE.md`.
- Where:
  - `docs/MANUAL.md` (the guide), `docs/REFERENCE.md` (the reference).
  - `docs/examples/`: every file the manual shows, including the Claude Code hook
    (`agent/hook/audit_contracts.py`, `settings.json`) and the `CLAUDE.md` rules
    (`agent/project_instructions.md`).
  - `tests/manual_examples.py`: the checker that runs the manual's commands. A command may end
    with `< FILE` to read `FILE` on standard input; other commands get an empty one.
  - Links updated in README, CONTRIBUTING, the plugin README, the skill and its `findings.md`;
    the skill now sends Claude to the command line for project files that import other modules.
- How to use: read `docs/MANUAL.md`; check it with `uv run python tests/manual_examples.py
  docs/MANUAL.md`.
- Tests: `tests/test_manual.py`: meta tests of the checker (true and wrong outputs, exit codes,
  `not-run` reasons, refused shell syntax, standard input, file and excerpt blocks, misplaced
  directives, wildcards, masked timings), the slow test that runs every example of the manual
  (74 commands, 54 file blocks, 0 failures, about 2 minutes), and the link test over the user
  documents. The new standard-input test failed before the checker change. Full suite on
  Python 3.11 (with coverage, 93.82%) to 3.15: 3056 passed on each, the manual run included.
- Checks: ruff and ruff format clean on `src` and `tests`; mypy strict clean on
  `tests/manual_examples.py`; `claude plugin validate --strict` passed for the plugin and the
  marketplace; the sdist contains `docs/examples/` (75 files) and no generated SARIF.
- Reviews: three independent reviews (newcomer reading, accuracy of prose against the code,
  completeness against the old manual and the reference) gave 63 findings; all were applied
  except the per-section links from the README to manual chapter 7.
- Decisions: ADR 0021.
- Known limits / follow-up:
  - The reference's examples are not run by the checker; converting them is follow-up work.
  - Chapter 6 was checked against Claude Code's documentation, and the hook was run with the
    documented event format, but nothing was run inside a Claude Code session, and installing
    the plugin from GitHub is untested (the manual says so).
  - The GitHub Action installs Custodes in its own environment, so audited modules cannot
    import a project's third-party packages. This is now documented (manual 7.1, Reference
    4.2); an action input for extra packages would remove the limit.
  - The README (about 1,200 lines) has not been given the same rewrite.
  - The manual's install steps assume the PyPI release (`pip install custodes`), which has not
    been published yet.

### F-044 Test suite portable to the C locale (GitHub's runners)  (status: done)
- What: GitHub CI had failed on every Python version since the first push (1 failed, 3054
  passed, 1 skipped). `test_a_sandbox_that_cannot_run_anything_earns_no_dynamic_credit`
  assumed that a 64 MB memory limit stops the sandbox worker everywhere. It does not: the
  worker's address space depends on the locale. On RHEL 9 (glibc 2.34) the worker reports
  243 MB before running user code under `en_US.UTF-8` or `C.UTF-8`, because glibc maps its
  213 MB locale archive, but it runs in 33 MB under `LANG=C`. On GitHub's Ubuntu runners it fit
  in 64 MB and ran the code. Reproduced locally with `LANG=C LC_ALL=C` (same assertion,
  `1.0 == 0.0`). The product was right; the test's assumption was wrong.
- Fix:
  - The behaviour (a sandbox that runs nothing earns no dynamic credit) is now tested by
    `test_a_sandbox_whose_worker_cannot_start_earns_no_dynamic_credit`. The worker's
    interpreter is a missing file (`sys.executable` set with `monkeypatch`), which makes the
    real sandbox fail to start the real worker in the same way on every platform. Nothing is
    stubbed.
  - The 64 MB case is kept unchanged as
    `test_a_sandbox_with_too_little_memory_earns_no_dynamic_credit`. It skips where a bare
    interpreter fits in 64 MB, as `tests/test_sandbox.py`'s memory test already did.
  - The measurement moved to `tests/interpreter_footprint.py`, shared by both tests.
- Docs: the `exec_memory_mb` and `MIN_EXEC_MEMORY_MB` docstrings, ARCHITECTURE, USAGE and the
  reference said the bare worker maps about 250 MB "on glibc"; they now say that this depends
  on the locale (about 250 MB under a locale from glibc's locale archive, about 35 MB under
  `LANG=C`).
- Tests: locally, the three affected tests pass under `en_US.UTF-8`; under `LANG=C`, the new
  test passes and the two 64 MB tests skip. Full suite under `LANG=C` on Python 3.11 (with
  coverage, 93.78%) to 3.15: 3055 passed and 2 skipped (the two 64 MB tests) on each. The two
  changed files under `en_US.UTF-8` on 3.12: 178 passed, none skipped.
- Also found: the repository's own `Custodes` workflow failed at the SARIF upload ("Resource not
  accessible by integration"). The repository was private when it ran, and the workflow does
  not grant `actions: read`, which the docs already say a private repository needs. The
  repository is public now.
- Known limits / follow-up: GitHub CI has not run on this change yet (the owner pushes), so
  the fix and the SARIF upload are unverified on GitHub itself.

### F-045 `custodes audit-tests`: static checks and mutation testing of test suites  (status: done)
- What: a new command and API that audit pytest/unittest suites (expansion spec v0.2, milestone 1).
  Static checks read each test with `ast` and Z3 (no code runs): `NO_ASSERTIONS`,
  `TAUTOLOGICAL_ASSERTION` (CRITICAL), `BROAD_EXCEPTION_SWALLOW`, `OVER_MOCKED_TEST`,
  `TRIVIAL_HYPOTHESIS_ASSUME` (HIGH, a new severity). Tests are collected as pytest collects them
  (last binding, `__test__`, module-level `if`/`try`/`with` blocks) and named by their node id
  relative to the project root. With `--target`, mutation testing: functions are mapped to the
  test files that explicitly import them (relative imports, every import of a name, and the
  methods that a `conftest.py` fixture's object is used with), and those files run with pytest in
  a fresh, resource-limited interpreter against each mutant. The run watches which target files
  are imported (whatever the name, finder or loader) and runs the mutant's text under the mutated
  file's own path, through a loader of the same class as the project's; nothing else is
  shadowed, no file is written, and report/log/debug/cache/temporary files go to a private
  directory. Plugins that would change how tests run (pytest-xdist, pytest-cov, pastebin) are
  turned off on the parsed configuration, never by command-line flags. KILLED only when a test
  fails in a run that imported the mutated file without collection errors; timeouts (also
  pytest-timeout), collection errors, crashes, failures before the import and loaders that cannot
  run a mutant are UNKNOWN, never kills; a control run after the mutants rejects tests that are
  not repeatable. A kill score below `--min-mks` is `WEAK_TEST_SUITE` (HIGH). Ctrl-C and SIGTERM
  stop every run and remove their files (exit 130/143); runs stop when Custodes is killed.
- Where: `src/custodes/testaudit/` (discovery, assertions, logic, mocks, checks, mapping, mutation,
  suite), `runtime/{pytest_runner,pytest_bootstrap,processes}.py`, the `SuiteRunner` port in
  `runtime/base.py`, `engines/mutants.spliced_module_source`, `reporting/models.AuditTestsReport`,
  terminal and SARIF rendering, `cli.py` (`audit-tests`, SIGTERM handling), `api.audit_tests`.
- How to use: `custodes audit-tests tests --target src [-j 4] [-f json|sarif] [--fail-on critical]`.
- Tests: tests/test_audit_tests_static.py (43), tests/test_audit_tests_mutation.py (60, plus
  parametrized cases), tests/test_audit_tests_cli.py (11); fixture project
  tests/fixtures/audit_tests; manual §7.6 examples (docs/examples/test_audit/) run by
  tests/test_manual.py. Last run: Slurm job 9200240 (snapshot of this change, `LANG=C`): 3193 passed, 2 skipped on each of Python 3.11 to 3.15, coverage 92% on 3.11; `ruff check`, `ruff format` and `mypy --strict` clean; manual checker: 78 commands run, 58 files compared, 0 failures.
- Review: two adversarial reviews. The first (44 findings over static checks, mutation, runner and
  interfaces; 41 confirmed, 1 refuted, 2 plausible) and the second (28 confirmed: 8 runtime,
  4 mutation, 8 static, 8 mapping) were fixed with a reproducing test for each code
  defect first. One deviation from the second review: `except Exception: pass` with an `else`
  that fails the test stays a HIGH `BROAD_EXCEPTION_SWALLOW` (it is `pytest.raises(Exception)`
  written out and passes for any error), with a message that says so.
- Decisions: ADR 0022.
- Known limits / follow-up: `--changed-only`/`--base` are milestone 3 (not implemented). A survivor
  may be an equivalent mutant. The granularity is the test file. A test that starts a subprocess
  runs the code from disk. The private pytest cache uses `config._inicache` (a private pytest
  attribute, pytest 7 to 9; a pytest without it stops the run with a usage error). In a mutant
  served for pytest's assertion rewriting, an `assert` fails with a plain message. Output files
  of plugins other than junitxml, log_file, html, json-report, report-log and debug are not
  redirected. On SIGKILL of Custodes the runs stop, but a temporary directory may remain.
  beartype and typeguard are covered by equivalent loaders and decorators in the tests, not by
  the packages themselves. The static `SOLVER_UNKNOWN` branch has no test (no deterministic
  query that Z3 leaves undecided). Linux is the only platform tested (milestone 2).
- Follow-up (2026-12-20), after the milestone 1 report:
  - beartype and typeguard are now dev dependencies, and three tests in
    tests/test_audit_tests_mutation.py run audit-tests under the real packages:
    - `beartype.claw.beartype_package`;
    - typeguard's `install_import_hook`;
    - typeguard's `@typechecked`.
    The equivalents stay. Breaking the same-class loader made the two import-hook tests fail.
    Leaving the mutant's text out of `linecache` made the `@typechecked` test fail. With the
    code as it is, all three pass. REFERENCE 7.3 names the packages.
  - Slurm job 9202455 (`LANG=C`) passed on Python 3.11 to 3.15, these tests included: 3197
    passed and 2 skipped on each version, coverage 92% on 3.11.
  - The static `SOLVER_UNKNOWN` branch stays untested. The checks translate linear arithmetic
    only, so every query is decidable, and Z3 can end `UNKNOWN` only at the time limit, which
    is not deterministic. (Fermat's n = 3, which the spec engines' tests use, is nonlinear and
    is not translated.)
  - The other milestone 1 decisions stand:
    - `except Exception: pass` with a failing `else` stays a HIGH `BROAD_EXCEPTION_SWALLOW`;
    - the private cache uses `config._inicache`, and a pytest without it stops with a usage
      error;
    - the limits listed above stay.

### F-046 License: Apache-2.0, with a NOTICE file  (status: done)
- What: Custodes is released under the Apache License 2.0 again, by the author's decision of
  2026-12-20, in place of MITNC-1.0 (F-042). It is open source in the OSI sense. The MIT
  License was chosen first that day and replaced before it was committed.
- Where:
  - `LICENSE`: the verbatim text from apache.org, as in commit d9922a0.
  - `NOTICE` (new): `Custodes` and `Copyright 2026 Ali Alavi`.
  - `pyproject.toml`: `license = "Apache-2.0"`, `license-files = ["LICENSE", "NOTICE"]`, and
    `NOTICE` in uv's cache keys.
  - `CITATION.cff`: `license: Apache-2.0` replaces `license-url`.
  - `plugins/custodes/.claude-plugin/plugin.json` and the plugin README.
  - README: the badge, the BibTeX entry and the License section, which still names the
    third-party files that keep their own terms.
  - CONTRIBUTING, ARCHITECTURE, REFERENCE (with a row for `NOTICE`), the CHANGELOG and the
    license note in SPECS.md.
- Tests: `tests/test_packaging.py`.
  - `LICENSE` has the SHA-256 of apache.org's text.
  - `NOTICE` names the author from `pyproject.toml` as the copyright holder.
  - The installed metadata gives `License-Expression: Apache-2.0`, both license files, and no
    license classifier.
  - `CITATION.cff` has `license: Apache-2.0` and no `license-url`.
  - No living document contains `MITNC`, `LicenseRef-`, `NO CLAUDE`, `source-available` or the
    word `MIT`.
  - The plugin manifest agrees with `pyproject.toml`, as before.
  - The changed tests failed before the change: 7 of 16. After it, all 16 passed.
  - tests/test_manual.py passed with tests/test_packaging.py (27 tests), and ruff,
    `ruff format` and `mypy --strict` are clean. The full suite runs in GitHub's CI on the push;
    the rest of the tree is what Slurm job 9202455 tested (see F-045).
- Checks:
  - `LICENSE` is byte-identical to the file of commit d9922a0.
  - `uv build` passed. The wheel has `License-Expression: Apache-2.0` and both files under
    `dist-info/licenses/`, identical to the repository's; the sdist has both.
  - `twine check --strict` passed for both.
  - cffconvert validated `CITATION.cff` against CFF 1.2.0.
  - `claude plugin validate --strict` passed for the plugin and the marketplace.
- Decisions: ADR 0023, which supersedes ADR 0020.
- Known limits / follow-up:
  - Not verified until the change is pushed: GitHub's license detection and PyPI's display.
  - Commit d9922a0 carries Apache-2.0, and commits d253c05 to 94ebdec carry MITNC-1.0.
  - Nothing here is legal advice.

### F-047 Linux, macOS and Windows: sandbox modes  (status: done)
- What: Custodes imports and runs its static checks on every platform. Code it runs
  (implementations, mutants, test suites) is isolated as well as the platform allows, and
  every report that ran code says how, and what that mode does not protect against.
- Where:
  - `runtime/capabilities.py` (new): `PlatformFeatures`, `SandboxMode`, `SandboxCapabilities`
    (with `process_cleanup` and fixed-sentence `warnings`), `current_features`,
    `strongest_mode`, `sandbox_capabilities`.
  - `runtime/windows_job.py` (new, Windows only): job objects through `ctypes`.
  - `runtime/processes.py`: `start_contained` / `ContainedProcess` (a new session and `killpg`
    on POSIX; a job object, else `taskkill /T`, on Windows).
  - `runtime/worker.py`: protocol 2 (`memory_mb`, `cpu_s` may be `null`; `alarm`), and a
    timer-thread alarm with a per-call ticket.
  - `runtime/sandbox.py` and `runtime/pytest_runner.py`: they use the mode and expose
    `capabilities` and `sandbox_used`.
  - `runtime/pytest_bootstrap.py`: platform guards.
  - `reporting/models.py`: `SandboxReport`, plus `AuditReport.sandbox` and
    `AuditTestsReport.sandbox`.
  - Terminal output (the mode's warnings, and a summary note), SARIF
    (`run.properties.custodes.sandbox` plus `toolExecutionNotifications`), and the MCP
    `AuditResult.sandbox`.
  - `config.py`: `AuditConfig.sandbox_mode`.
  - `cli.py`: `--sandbox-mode` on `audit` and `audit-tests`.
  - `errors.SandboxModeError`.
  - `reporting/sarif._file_uri`: drive and UNC paths in the fallback.
  - CI: `mypy --platform win32` and `--platform darwin` in the lint job, and a `portable` job
    on `macos-latest` and `windows-latest` with Python 3.11 and 3.14.
- How to use: nothing to do; `custodes audit` and `audit-tests` pick the platform's mode.
  `--sandbox-mode posix-basic|subprocess-timeout` forces a weaker one.
- Tests:
  - `tests/test_sandbox_modes.py` (new):
    - mode selection for injected Linux, macOS, Windows and Windows-without-job-objects
      features;
    - a weaker mode, refusal of a stronger one, detection on this machine;
    - real workers in the forced weaker modes: no memory limit, a CPU limit only in
      `posix-basic`, a busy loop interrupted by the timer thread, a swallowed interrupt and
      a blocked call ending as time-outs;
    - real pytest runs in both weaker modes;
    - the `sandbox` field of `audit` and `audit-tests` reports (`None` when nothing ran);
    - SARIF and terminal output;
    - `--sandbox-mode` from the command line, and its usage errors;
    - an AST scan that no module uses a POSIX-only name at import time (with a test of the
      scan itself);
    - a subprocess with `resource` made unimportable that imports every module, runs the
      static checks and an audit, and picks `subprocess-timeout`.
  - `tests/test_sandbox.py` follows the protocol constant and the moved `wait_for_exit`.
  - `tests/test_sarif.py` has the Windows drive and UNC URI cases.
  - Last local runs:
    - `tests/test_sandbox_modes.py`: 26 passed;
    - `tests/test_sandbox.py` and `tests/test_sandbox_recovery.py`: 83 passed;
    - the MCP, terminal, SARIF, models, CLI, audit-tests CLI, CLI errors and API files with
      `test_sandbox_modes.py`: 491 passed.
  - `mypy --strict` is clean for Linux, `--platform win32` and `--platform darwin`, and ruff
    is clean.
- Decisions: ADR 0024.
- Known limits / follow-up:
  - The `portable` CI job passes on macOS and Windows, on Python 3.11 and 3.14 (commit
    `c889192`, 2026-12-23). It covers the portable tests, not the full suite.
  - No memory limit on macOS or Windows. A job-object memory limit was left out because it
    counts committed memory, not address space.
  - A process could start a child between `CreateProcess` and the job assignment; that gap is
    accepted and documented.
  - The MCP `verify_python_impl` result does not carry the sandbox section.
  - Regression found on Slurm (job 9224523, Python 3.12) and fixed. uv's CPython 3.12 build
    has no `os.pidfd_open`, and narrowing `except (AttributeError, OSError)` to `OSError`
    broke every sandbox run there. `processes._wait_on_pidfd` now checks for the function.
  - Its regression test was itself wrong on two builds (Slurm job 9226309). On uv's 3.12,
    which lacks the function, `monkeypatch.delattr` raised. On 3.15, `subprocess` decides at
    import whether it can use `os.pidfd_open` (`_CAN_USE_PIDFD_OPEN`), so deleting the
    function broke `Popen.wait` itself, a state no real build is in. The test now clears both,
    as such a build has them. The code was not changed.
    `test_a_python_built_without_pidfd_open_still_waits_for_its_workers` deletes it and runs
    a real worker; it failed before the fix and passes after it.

### F-048 Incremental runs and the action's modes  (status: in-progress)
- What: `--changed-only` and `--base REF` gate only the files a change touched. When nothing
  matched, the run says `NO_TARGETS` instead of `PASSED`. The GitHub Action can audit specs,
  test suites or both, optionally only what a pull request changed.
- Where:
  - `changes.py` (new): `changed_files`, `ChangedFiles`, `CHANGED_ONLY_BASE`.
  - `errors.ChangeSetError`.
  - `api.audit_paths(changed=)` and `api.audit_tests(changed=)`.
  - `testaudit/suite.py`: `SuiteAuditRequest.changed`, and `_Incremental` (unchanged target
    modules become `resolution_only`).
  - `reporting/models.py`: `ChangeReport` (with a validator that ties `no_targets` to
    `audited`), plus `AuditReport.changes` and `AuditTestsReport.changes`.
  - Terminal output (the `changes:` line, the `NO_TARGETS` verdict and summary), and SARIF
    (`run.properties.custodes.changes`).
  - `cli.py`: the options and the `NO_TARGETS` warning.
  - `action.yml`: the inputs `mode`, `tests`, `target`, `base-ref`, `min-mks`, `tests-args`
    and `tests-sarif-file`, the outputs `audit-exit-code`, `tests-exit-code` and
    `tests-sarif-file`, and a second SARIF upload.
  - CI: the `action` job also runs `mode: both`.
- How to use: `custodes audit src --base origin/main`; `custodes audit-tests tests --target src
  --changed-only`; in the action, `base-ref: origin/main` with `fetch-depth: 0`.
- Tests:
  - `tests/test_changes.py` (new, real git repositories):
    - unstaged, staged, untracked and ignored files;
    - a clean tree;
    - deleted and renamed files;
    - the merge base ignoring what the base gained since;
    - subdirectories and resolved paths;
    - bad refs (missing, option-like, empty), outside a work tree, no commits, unrelated
      histories, no git binary;
    - `audit` filtering of directories and named files, and a missing path still being an
      error;
    - `NO_TARGETS` in the terminal, the summary and JSON;
    - `--base` from the command line, and the usage errors;
    - `audit-tests` checking only changed tests;
    - mutating only changed targets with all their tests;
    - `NO_TARGETS` for `audit-tests`.

    Last local run: 21 passed.
  - `tests/test_github_action.py`:
    - the input and output sets, with the backward-compatible defaults;
    - both uploads;
    - `min-mks`;
    - mode `audit-tests` and mode `both`;
    - a bad mode and empty tests;
    - `base-ref` on a real repository.

    Last local run: 17 passed.
- Decisions: ADR 0025.
- Known limits / follow-up:
  - git runs in the current directory, so run Custodes inside the repository.
  - The MCP tools have no incremental mode (they audit source text). Update (F-050): the
    new `audit_tests` tool takes `changed_only` and `base`.
  - The action's new inputs have run only locally until the `action` CI job runs on a push.

### F-049 icontract and deal contracts  (status: done)
- What: code bases that already write contracts with icontract or deal are audited without
  rewriting them. `--libraries icontract,deal` reads their lambda conditions as clauses. A
  contract that cannot be read stops that function with the reason, never a partial audit.
  Without the option, the report says how many functions it left out and which option reads
  them.
- Where:
  - `adapters/library_contracts.py` (new): `library_clause`, `READ_DECORATORS` and
    `ACCEPTED_DECORATORS`.
  - `ir/module_scope.py`: `ContractLibrary`, `CONTRACT_LIBRARIES`, `LIBRARY_DECORATORS`,
    `LibraryDecorator`, `LibraryNames`, and `ModuleScope.libraries`, `library_member`,
    `library_decorator` and `unresolved_library`.
  - `adapters/base.py`: `AdapterOptions` and `AdapterResult.unread_contracts`. Adapters take
    options.
  - `adapters/python_adapter.py`: clauses in decorator order, the opt-in rules, and the stray
    scan.
  - `ir/schema.py`: `Implementation.contract_libraries`. `ir/z3_encoder.py` and
    `engines/mutation.py` treat the decorators read as transparent.
  - `config.py`: `AuditConfig.contract_libraries`.
  - `api.py`: options passed to every adapter, and `AuditReport.unread_contracts`.
  - `reporting/terminal.unread_contracts_note`.
  - `cli.py`: `--libraries` on `audit` and `diff`.
  - deal and icontract as dev dependencies only.
- How to use: `custodes audit src --libraries icontract` (or `deal`, or `icontract,deal`).
- Tests: `tests/test_library_contracts.py` (new) and the fixtures in
  `tests/fixtures/libraries/`. The tests cover:
  - every decorator form, the import styles, decorator variables, star imports, keyword
    arguments, `enabled=False`, `deal.implies`, the `_` short form, and the clause order
    mixed with Custodes' clauses;
  - 30 unreadable forms, each with its reason and line, plus a rebound builtin, a rebound
    library name, methods and stray calls;
  - the opt-in: counted, not read, and the partial-contract error;
  - an audit of both fixtures that finds the vacuous, tautological and weak contracts, with
    a symbolic MKS of 1.0 for the strong one, plus a broken body and a `diff` against a
    Custodes contract;
  - differential checks against the real icontract 2.7.3 and deal 4.24.6: 3 preconditions on
    81 inputs, called both positionally and by name, and 4 postconditions on 441
    input/result triples;
  - the CLI: JSON `unread_contracts`, the stderr and terminal notes, and an unknown library
    (exit 2);
  - a subprocess check that reading imports neither library.

  Last local run, together with the adapter, IR, SMT-LIB and terminal suites: 502 passed.
  Ruff and `mypy --strict` are clean. In the full suite on Python 3.11 to 3.15 (Slurm job
  9226309), every one of these tests passed.
- Decisions: ADR 0026.
- Known limits / follow-up:
  - `OLD`/`snapshot`, `deal.raises`/`reason`, `deal.chain`/`inherit`/`dispatch` and
    invariants are not read (the function is not audited, with the reason).
  - Contracts on methods are not audited, the same as Custodes' own.
  - To run the code (cross-checks, dynamic mode), the library must be installed where
    Custodes runs; otherwise the report has `PROOF_UNCHECKED`.
  - The MCP tools do not take `libraries` yet (milestone 5 changes their schema). Update
    (F-050): `audit_python_spec` takes `libraries`; `diff_python_specs`, `verify_python_impl`
    and `score_spec_rlvr` do not.

### F-050 Benchmark report, test-suite tasks and the `audit_tests` tool  (status: done)
- What: a benchmark run can be kept as a Markdown report that comes out the same every time. It
  counts how each spec and test suite falls short (its *failure modes*), shows surviving
  mutants, and records what reproduces the run. A suite can now check test suites as well as
  specs, and a small corpus checks every failure mode offline in CI. Coding agents get the
  test audit as an MCP tool, and the Claude Code plugin tells them to use it and how to fix
  what it finds. The README, the manual and the reference open with the test audit, which
  needs no contracts.
- Where:
  - **Failure modes:** `bench/failure_modes.py` (new): `spec_failure_modes`,
    `suite_failure_modes`, `MODE_DESCRIPTIONS` and `REPORTED_MODES`.
  - **Schema:** `bench/schema.py`: `TestSuiteTask`, `SourceFile`, `TestSuiteResult` and
    `MutantExample`; failure modes and survivors on `TrapResult`, `TaskResult` and
    `CandidateResult`; `SuiteReport.test_suites` and `ModelBenchReport.test_suites_skipped`.
  - **Reward:** `bench/reward.py`: `score_spec` returns a `ScoredSpec`, and
    `compute_rlvr_reward` is unchanged.
  - **Runner:** `bench/runner.py`: `Corpus`, `load_corpus`, `parse_corpus` and
    `evaluate_test_task`.
  - **Corpus:** `bench/datasets/regression.jsonl` (new).
  - **Report:** `reporting/markdown.py` (new): `render_bench_markdown`, `collect_provenance`
    and `generated_at`.
  - **CLI:** `cli.py` adds `bench --report-md`. `reporting/terminal.py` lists the test-suite
    tasks. `errors.BenchReportError` is new.
  - **MCP:** `mcp_server.py` adds the `audit_tests` tool, `libraries` on `audit_python_spec`,
    and the tests workflow in `INSTRUCTIONS`. `mcp_test_audit.py` (new) is the agent-facing
    summary.
  - **Plugin:** the skill `plugins/custodes/skills/audit-tests/SKILL.md` (new), and updates to
    the audit-specs skill, the plugin's README and both manifests.
  - **CI:** the `regression` job in `.github/workflows/ci.yml`.
  - **Docs:** the README (a new opening for tests and the honest install, quickstart steps 1-2
    on tests, the bench and MCP sections), manual 2.4 (new) and 7.5, chapter 6's rules and the
    plugin, reference 3.3 (new), 4.3 and 7.6, `bench/datasets/README.md`, ARCHITECTURE,
    CHANGELOG and CONTRIBUTING. The documents say plainly that Custodes is not on PyPI yet,
    and how to install it from GitHub until it is.
- How to use:
  - `SOURCE_DATE_EPOCH=0 custodes bench --suite regression --evaluate-traps --report-md r.md`
  - the MCP tool: `audit_tests(tests=["tests"], target="src/pricing.py", project_root=...)`
- Tests:
  - `tests/test_bench_report.py` (new):
    - the failure modes of every gate and question;
    - corpus parsing (valid, invalid and duplicate records), and that the corpus plants every
      plantable mode;
    - the renderer (counts, escaping of `|` and backticks, round-robin survivors,
      provenance, model runs, `SOURCE_DATE_EPOCH`);
    - the whole regression corpus through `run_suite` (slow);
    - a byte-identical report from two CLI runs with `--jobs 1` and `--jobs 2` (slow);
    - exit 2 for an unwritable path and for a bad `SOURCE_DATE_EPOCH`;
    - a model run with a fake generator.
  - `tests/test_mcp_audit_tests.py` (new), through the MCP client with real pytest runs:
    - weak, good and static-only suites;
    - tests that cannot run;
    - a relative `python`;
    - nine invalid argument sets;
    - `changed_only` in a git repository;
    - the summary's ordering, its limits and how it splits a message into reason and fix.
  - `tests/test_mcp_server.py`: the five tools' input and output schemas, descriptions and
    annotations.
  - `tests/test_packaging.py`: every plugin skill's frontmatter, and the tools table.

  Full local suite (Python 3.11, 16 workers): 3369 passed. Slurm job 9226309 (C locale,
  full suite): 3367 passed and 2 skipped on 3.11 (coverage 91.69%), 3.13 and 3.14. On 3.12
  and 3.15, F-047's pidfd regression test failed, a fault of the test, fixed since (see
  F-047; Slurm job 9226703 then passed the sandbox suites on all five versions). Ruff is
  clean, and so is `mypy --strict` for Linux, Windows and macOS (61 files).
  A wheel built from the tree serves the five tools through `uvx --from <wheel> custodes
  mcp`, and in a fresh environment `custodes bench --suite regression --evaluate-traps
  --report-md` passes from it (gold 2/2, traps 6/6, test suites 5/5).
- Decisions: ADR 0027.
- CI: the `regression` job passes on GitHub (commit `c889192`, 2026-12-23).
- Known limits / follow-up:
  - Test-suite tasks run one after another, not in the `--jobs` pool.
  - `--model` scores only spec tasks.
  - A Claude Code session that uses `audit_tests` and the `audit-tests` skill has not been
    tested.
  - Until Custodes is on PyPI, the plugin's `uvx --from custodes==0.1.0` server cannot
    start; the documents give the GitHub command instead.

### F-051 The same results on Windows  (status: done)
- What: Custodes gives the same results on Windows as on Linux. Before this change, two
  things differed:
  - A spec nested more than about 47 levels deep could not be serialised on Windows.
  - A SARIF file URI for a name with a lone surrogate depended on the host.

  Both came to light in the first run of the `portable` CI job on Windows. That run also
  showed six tests that assumed POSIX.
- Where:
  - `ir/parser.py`: `MAX_EXPRESSION_DEPTH` lowered from 64 to 32.
  - `reporting/sarif.py`: `_file_uri` builds the URI from the path's text and never calls
    `as_uri()`.
  - `runtime/windows_job.py`: `Job.active_processes` and `Job.wait_until_empty` use
    `QueryInformationJobObject`.
  - `runtime/processes.py`: `ContainedProcess.finish` waits until the job is empty, for at
    most `JOB_EXIT_WAIT_S` = 10 s.
  - `runtime/pytest_runner.py`: on Windows, removing the scratch directory is retried for
    5 s; if it still fails, the result is an `ExecutionError`, not a raw `PermissionError`.

  The second Windows CI run showed the job problem on Python 3.11. `finish` waited only for
  the top process, and on Windows a virtualenv's `python.exe` is a launcher that starts the
  real interpreter as a child. That child could still hold the run's `output.log` open when
  the scratch directory was removed (WinError 32). The failure was intermittent: the test
  passed in the first run.
- How to use: nothing to do. A clause nested more than 32 levels deep is an
  `UNSUPPORTED_SPEC` error ("expression is too deeply nested to analyse").
- Tests:
  - `tests/test_parser.py`:
    - new: `test_every_accepted_spec_serialises_within_the_windows_serialiser_limit` nests the
      deepest accepted unit of each shape inside 155 + 25 extra models on Linux. With the old
      limit it fails there for `compare` and `boolop`, the two shapes that failed on Windows;
    - the no-`eval` scan now reads files as UTF-8.
  - `tests/test_sarif.py`:
    - URIs are turned into paths with `url2pathname`;
    - paths are replaced in JSON-escaped form;
    - the module's doctests cover `_file_uri`.
  - `tests/test_python_adapter.py`: the file is written as bytes.
  - `tests/test_sandbox_modes.py`:
    - the cleanup expected on Windows is `job-object`;
    - new, Windows only: `test_a_finished_run_has_let_go_of_its_output_before_finish_returns`.
      A run's grandchild holds the log open, and the log must be deletable as soon as
      `finish` returns.

  Last local run of these four files: 698 passed.
- Decisions: ADR 0028, which supersedes point 2 of ADR 0008.
- Second fix (2026-12-23): the CI run of `ffa3215` still failed the portable tests on Windows,
  on Python 3.11 and 3.14. The probable cause, from reading the code (the job's log was not
  available): `wait_until_empty` trusted the job's count of active processes, and Windows can
  lower that count before an exiting process has closed its files. `Job.terminate` now keeps a
  handle to each process of the job, and `wait_until_empty` waits for those first. A process
  handle is signalled only once the process's own handles are closed. This has been
  type-checked for Windows, and CI then passed there (below).
- CI: the `portable` job passes on Windows on Python 3.11 and 3.14 (commit `c889192`,
  2026-12-23). The failure had been intermittent, so if WinError 32 on `output.log` comes back,
  start here. The limits come from pydantic-core's source (255, and 99 on Windows).

### F-052 Documentation by situation, ready for the first release  (status: in-progress)
- What: the README, the manual and the examples start from the reader's situation ("my tests
  pass, but do they check anything?") and not from the engines. Each use has one small example.
  Before this, the README had 1,417 lines and the manual 3,991, and both repeated the reference.
- Where:
  - `README.md`: the problem, one worked example, a table of uses, installation and limits.
  - `docs/MANUAL.md`: rewritten; one section for each situation, tests first.
  - `docs/AI_AGENTS.md` (new): the manual's old chapter 6, shortened.
  - `docs/examples/README.md` (new): every example by situation, with the command to run and the
    text to look for. `examples/README.md` (new) points to it.
  - `docs/examples/ci/custodes-tests.yml` (new): a pull-request check for tests.
  - `docs/REFERENCE.md`: took over the facts that only the README had.
  - `pyproject.toml`: a new summary line, and the macOS and Windows classifiers.
- Fixed on the way: the README and the reference showed the GitHub Action with `target:` and
  nothing else. The action's own environment has no pytest, so that workflow could not run the
  tests. The documents now install the project in the job and pass `tests-args: --python python`.
- Tests: `tests/test_manual.py` now runs every command of the README, the manual and the guide
  for AI agents, and every row of the examples index. `tests/test_cli_and_sarif.py`: the README
  no longer quotes this repository's own workflow, so that comparison is gone. A new test checks
  that the workflows users copy pin their actions. Full suite on Python 3.11 (Slurm job
  9252301): 3412 passed, 1 skipped. Ruff and `mypy --strict` for Linux, Windows and macOS are
  clean. The built wheel passes `twine check --strict`, and the first examples run from it in a
  fresh Python 3.12 environment.
- Missing for `done`: the release itself. The documents already say `pip install custodes`, so
  they are only true once `v0.2.0` is on PyPI. `custodes-tests.yml` and the action with
  `--python python` have not run on GitHub.
- Release attempt (2026-12-23): the tag `v0.1.0` built, and trusted publishing logged in and
  created the PyPI project, but PyPI refused `custodes-0.1.0-py3-none-any.whl`: "This filename was
  previously used by a file that has since been deleted". Nothing was uploaded. The
  second attempt, `v0.1.1`, failed at the same step. The cause of both: an unrelated project
  published 18 versions of `custodes` in 2023, 0.0.1 to 0.1.1 (packages.ecosyste.ms and the
  Internet Archive's copy of the PyPI page agree), and was deleted later. The first release is
  therefore 0.2.0, with the same code. The error text of the second attempt was not read.
