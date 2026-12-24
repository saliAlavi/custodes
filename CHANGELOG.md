# Changelog

All notable changes to Custodes are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.2.0] - 2026-12-23

The first version: `pip install custodes`. It starts at 0.2.0
because an unrelated project used the name `custodes` on PyPI in 2023, up to version 0.1.1, and
PyPI never accepts a deleted file's name again. The tags `v0.1.0` and `v0.1.1` mark release
attempts that PyPI refused. Custodes was developed under the working name SpecAudit
and renamed before its first release (ADR 0018). The distribution, the import package and the
command are all `custodes`. The environment variables are `CUSTODES_RUNTIME_CHECK` and the
like, and the base exception is `custodes.errors.CustodesError`.

### Added

- **Contracts.** `@requires`, `@ensures`, `@invariant` and `@spec_meta(nondeterministic=...,
  domain_bounds=...)` decorators, and the equivalent `requires:` / `ensures:` / `invariant:`
  docstring lines.
  - The decorators are zero-overhead metadata.
  - With `CUSTODES_RUNTIME_CHECK=1`, every call is checked and a failed clause raises
    `ContractViolation`. Its message shows an integer too long to print as
    `<int with about N digits>`, on every Python version.
  - Contracts are read statically with `ast`; reading a spec never executes the module.
  - Module-level functions are audited. The decorators are recognised when imported from
    `custodes` (also renamed, or as `import custodes as cu` with `@cu.ensures`), through a
    module-level alias (`pre = requires`) or decorator variable
    (`positive = ensures("result > 0")`), and with the `try: from custodes import ...` /
    `except ImportError:` fallback idiom.
  - A contract that is not audited is a CRITICAL `UNSUPPORTED_SPEC` load error that names the
    function (`Account.withdraw`, `outer.<locals>.bump`), so the gate fails instead of skipping
    it: contracts on methods, on nested functions, on functions defined inside a module-level
    `if`, `try`, `with`, `for` or `while` block, and contracts applied without `@`. So are a
    contracted function that is defined twice or declared `global` in any function, and a
    decorator name that may not be Custodes' when it is used (bound twice, or inside a block).
  - Docstring clauses follow Python's docstring indentation rules (a tab moves to the next
    multiple of 8 columns), and a `#` comment ends at the end of its own line.
- **icontract and deal contracts** (ADR 0026). `--libraries icontract,deal` (`audit`, `diff`;
  `AuditConfig.contract_libraries`) reads `@icontract.require/ensure(lambda ...)` and
  `@deal.pre/post/ensure(lambda ...)` as clauses, statically, following each library's calling
  convention. Neither library is a dependency.
  - A contract Custodes cannot read (not a lambda, `OLD`, `@deal.raises`, `@deal.chain`, ...)
    is a CRITICAL `UNSUPPORTED_SPEC` error, and the function is not audited, never partly.
  - Without the option, functions whose only contracts are a library's are counted in the
    report's `unread_contracts` and named on stderr with the option that reads them.
  - The reading is tested against the real libraries on input grids.
- **Clause language**, parsed with `ast` only (no `eval`/`exec`):
  - arithmetic, including Python floor division and modulo, and `**` with a literal exponent
    0..16;
  - comparison chains, `in` / `not in`, `and` / `or` / `not`;
  - `implies`, `iff`, `xor`, conditional expressions and indexing (negative indices included);
  - `abs`, `min`, `max`, `len`, `int`, `float`, `bool`;
  - bounded `forall` / `exists`, which can nest.

  Expressions may nest up to 32 levels, the same on every platform. That is the deepest that
  pydantic can serialise on Windows with room to spare (ADR 0028).

  The types are `int`, `float` (analysed as Z3 reals), `bool`, `str` and `list[T]`. A clause that
  would raise counts as false. `float(e)` is a real conversion also for a `float`-declared value,
  which may hold a Python `int` that `float()` rounds or rejects. Module-level literal constants
  are inlined unless the module may write them (`globals()`, `setattr`, `global`). A string with
  a lone surrogate (U+D800..U+DFFF), as a literal or a constant, is an `UNSUPPORTED_SPEC` error.
- **SMT-LIB2 specs** (`.smt2`, `.smt`) in Custodes' block and naming convention. A file can hold
  several functions. The adapter supports domain bounds, macro-expanded `define-fun` helpers
  (their `Int` and `Real` arguments are converted as Z3 converts them), `:named` terms (read as
  abbreviations) and `push`/`pop` scopes (`push N` included). Each clause must mean what Z3's own
  parser reads, or the block is rejected.
- **Engine 1 (vacuity):** six checks, with witnesses replayed in Python.
  - CRITICAL: vacuous precondition, unsatisfiable spec, tautological postcondition (the hard
    gate).
  - WARNING: redundant clauses, under-specified output, and partial clauses that can raise.
- **Engine 2 (mutation):** deterministic single-point mutants in six operator families:
  arithmetic, relational, constant, branch, boolean and return.
  - Symbolic mode proves mutants killed or equivalent with Z3, or finds a survivor with a
    witness (also for `str` comparisons with `""`).
  - Dynamic mode runs the mutants on sampled valid inputs in a sandbox.
  - Reports the mutation kill score (MKS) and its lower bound with unknown mutants counted, and
    a `WEAK_SPEC` warning that shows up to five surviving mutants with diffs and witnesses.
- **Engine 3 (equivalence):** pairwise spec equivalence with distinguishing witnesses,
  implication checks, clustering of candidate specs, and disambiguation questions.
- **Engine 4 (implementation):** a symbolic proof (`VERIFIED_PROVEN`) or a counterexample for
  loop-free functions; otherwise checking on sampled valid inputs (`VERIFIED_BOUNDED`).
  - Every proof is cross-checked by running the implementation in the sandbox on up to 50
    sampled valid inputs (`cross_check_samples` in JSON, a `cross-checked:` line in the
    terminal). A sample that breaks the contract makes the verdict `VIOLATED` (dynamic), with a
    `PROOF_CONTRADICTED` WARNING that names the cause (the float abstraction, a character above
    U+2FFFF, a timeout, or a model that does not match the code). When no sample can run, the
    proof stands with a `PROOF_UNCHECKED` INFO. Python is the reference semantics.
  - Two list parameters of the same type may be the same object (`f(a, a)`), and the symbolic
    model covers that; such a counterexample is marked and not replayed.
  - The `OverflowError` of converting a large `int` to `float` (magnitude 2**1024 - 2**970 or
    more) is modelled.
  - A module whose code can change at run time what a name refers to (`builtins.abs = ...`,
    `globals()`, `setattr`, `sys.modules`, dunder attribute stores) is detected statically, and
    its functions are checked on samples instead of being translated.
- **Bounded-quantifier retry:** a quantified query that Z3 cannot decide is retried with an exact
  bounded expansion. Every witness found this way is genuine. `UNKNOWN` is never reported as a
  pass.
- **Abstraction notices:** `FLOAT_ABSTRACTION` and `STRING_ABSTRACTION` INFO findings say when a
  verdict rests on real arithmetic or on Z3's string alphabet.
- **Findings:** 25 kinds in four severities (CRITICAL, HIGH, WARNING, INFO). HIGH is used only
  by `custodes audit-tests`; spec audits use the other three.
- **CLI** `custodes` with `audit`, `audit-tests`, `diff`, `disambiguate`, `bench` and `mcp`.
  - Output as terminal text, JSON (the report plus `passed` and `failure_reasons`) or SARIF
    2.1.0. `audit --output` picks the format from the file suffix.
  - A CI gate with `failure_reasons`: CRITICAL findings, undecided hard-gate checks, unverified
    implementations, and an MKS (or its lower bound) below `--min-mks`.
  - Exit codes: 0 passed, 1 the gate failed, 2 a usage, load, LLM-unavailable or internal error.
  - `audit` reports a path that does not exist or cannot be read (no permission, a name that is
    too long) as a CRITICAL `UNSUPPORTED_SPEC` finding and still audits the other paths (exit 1);
    when nothing could be loaded it exits 2.
  - Output into a pipe whose reader has gone (`| head -1`) exits 2 with an `error:` line, never
    1, and also exits 2 when stderr goes into the same pipe (`2>&1 | head -1`); without a stdout
    (`>&-`) nothing is written in any format; the terminal report is written whole to a C/POSIX
    locale stdout that escapes surrogates.
  - The summary line counts the files read (`0 functions audited in 0 files` for a missing
    path). Scores are printed with as many digits as the comparison with `--min-mks` needs
    (`0.846`, not `0.85`, below 0.85). Messages use the singular and plural forms correctly.
  - When the implementation is `VIOLATED`, the terminal report, the `WEAK_SPEC` finding and the
    MCP `next_steps` say that a surviving mutant may be the correct behaviour.
  - All CLI output (reports, JSON, the `--version` line, summaries, errors and warnings) is
    written through `custodes.reporting.terminal`.
- **Linux, macOS and Windows** (ADR 0024). Every module imports on every platform, and the
  checks that only read code behave the same everywhere. Code that Custodes runs is isolated in
  the platform's *sandbox mode*:
  - `linux-rlimit` (Linux): memory and CPU limits, signal time-outs, and the process group plus
    the `/proc` token scan;
  - `posix-basic` (macOS): the CPU limit, signal time-outs and the process group;
  - `subprocess-timeout` (Windows): wall-clock limits, a timer-thread time-out, and a job object
    (`taskkill /T` where none can be made). After a run, Custodes waits until every process
    of its job has ended, so the run's files can be deleted.

  Reports that ran code have a `sandbox` section (`mode`, `memory_limit`, `cpu_limit`,
  `process_cleanup`, `warnings`). It is also in SARIF (`run.properties.custodes.sandbox`, with
  one `toolExecutionNotifications` warning each) and in the MCP `audit_python_spec` result. The
  terminal shows the warnings when the mode has any. `--sandbox-mode` on `audit` and
  `audit-tests` (and `AuditConfig.sandbox_mode`) selects a weaker mode; a stronger one is a
  usage error. CI type-checks for Windows and macOS and runs the portable tests and the commands
  on both.
- **Incremental runs** (ADR 0025). `--changed-only` (staged, unstaged and untracked files
  compared with `HEAD`) and `--base REF` (compared with the merge base of `REF`) on `audit` and
  `audit-tests` gate only what a branch changed. git runs with argument lists. Outside a
  repository, or with a ref that does not exist, the command stops with an error (exit 2).
  The report's `changes` object, the terminal and the one-line summary say how many changed
  files were audited and how many unchanged ones skipped. With no changed file, the verdict
  is `NO_TARGETS` (exit 0), never `PASSED`. The GitHub Action gained the inputs:
  - `mode` (`audit`, `audit-tests`, `both`);
  - `tests`, `target`, `tests-args` and `tests-sarif-file`;
  - `base-ref`;
  - `min-mks`.

  It also gained the outputs `audit-exit-code`, `tests-exit-code` and `tests-sarif-file`. Its
  defaults keep the earlier behaviour.
- **`custodes audit-tests`** checks a pytest/unittest suite (ADR 0022):
  - Static checks with `ast` and Z3, without running the tests: `NO_ASSERTIONS` (none, or none
    reachable) and `TAUTOLOGICAL_ASSERTION` (Z3-proved for every value or every number; a
    warning in tests about NaN or equality), CRITICAL; `BROAD_EXCEPTION_SWALLOW`,
    `OVER_MOCKED_TEST` (proven, or WARNING when heuristic) and `TRIVIAL_HYPOTHESIS_ASSUME`,
    HIGH. A static check that Z3 cannot decide is `SOLVER_UNKNOWN` and fails the gate.
  - Tests are collected as pytest collects them, named by their pytest node id; skipped tests,
    assertion helpers (also imported from the project's own files), checker calls and `raise`
    count as described in REFERENCE 6.4.
  - With `--target`, mutation testing: functions are mapped to the test files that explicitly
    import them (also through relative imports, every import of a name, and the methods a
    `conftest.py` fixture's object is used with), and only those files run against each
    mutant, with pytest in a fresh, resource-limited interpreter. The runs watch which target
    files are imported; the mutated file runs the mutant's text under its own path, through
    a loader of the kind the project uses (its own import hooks and pytest's assertion
    rewriting keep working; no file is written, line numbers, comments and
    `inspect.getsource` are right, nothing else is shadowed), with private temporary
    directories, report files and pytest cache. The project's pytest options are kept;
    pytest-xdist, pytest-cov and `--pastebin` are turned off on the parsed configuration of
    the plugins that are loaded. The tests must pass on the
    original code first, and again after the mutants (else they are not repeatable). A
    timeout (also from pytest-timeout), a collection error, a crash, a failure before the
    mutated file is imported, or a loader that cannot run a mutant makes a mutant `UNKNOWN`,
    never killed. A kill score below `--min-mks` is a HIGH `WEAK_TEST_SUITE` finding with the
    surviving diffs. Ctrl-C (exit 130) and SIGTERM (exit 143) stop every run at once and
    remove their files; runs also stop when Custodes is killed.
  - `--fail-on` (default `high`), `# custodes: ignore[KIND]` suppression comments (reported,
    in SARIF as `inSource` suppressions), JSON (`AuditTestsReport`) and SARIF output with rules
    tagged `testing`. Exit codes as for `audit`.
- **SARIF 2.1.0 export** for GitHub code scanning. It has one rule per finding kind (load errors
  use the `UNSUPPORTED_SPEC` rule, their finding kind), locations relative to the working
  directory, and stable partial fingerprints. It is validated against the official schema in the
  tests. A `file://` URI is built from the path's text, so a path gives the same URI on every
  host and Python version (ADR 0028).
- **GitHub Action** (`action.yml`, `uses: saliAlavi/custodes@v0.2.0`). It installs Custodes,
  audits the given paths, uploads the SARIF report to code scanning, and fails the step when the
  gate fails. Its inputs are `paths`, `args`, `sarif-file`, `upload-sarif`, `category`,
  `python-version` and `version`; its outputs are `exit-code` and `sarif-file`. It leaves the
  caller's `PATH` as it was.
- **GitHub workflow example** (`.github/workflows/custodes-example.yml`). It audits the examples
  offline and uploads the SARIF report to code scanning.
- **Examples:** `examples/withdraw.py` (passes), `examples/weak_withdraw.py` (fails with
  `WEAK_SPEC`) and `examples/withdraw.smt2` (the same contract in SMT-LIB2).
- **Claude Code plugin** (`plugins/custodes`, marketplace `.claude-plugin/marketplace.json`):
  `/plugin marketplace add saliAlavi/custodes`, then `/plugin install custodes@custodes`. It
  starts the MCP server with `uvx --from custodes==0.2.0 custodes mcp` and adds two skills:
  `audit-tests` and `audit-specs`. `audit-tests` tells Claude to audit the tests it writes or
  changes, and to kill surviving mutants with tests that tell them apart. It forbids trivial
  assertions and deleting, skipping or loosening tests (ADR 0027).
- **MCP stdio server** (`custodes mcp`) for coding agents such as Claude Code. Its five tools
  are `audit_tests`, `audit_python_spec`, `diff_python_specs`, `verify_python_impl` and
  `score_spec_rlvr`, each with an output schema.
  - `audit_tests` runs `audit-tests` on paths in the project, with `target`, `project_root`,
    `python`, `max_mutants` and `changed_only`/`base` (ADR 0027). It returns compact JSON:
    each finding's kind, file, line, a one-sentence reason, a fix, and its witness or mutant
    diff; each target function's kill score with its surviving mutants; and `next_steps` in
    the order to work through them.
  - `audit_python_spec` reads icontract and deal contracts with `libraries`.
  - Arguments are validated strictly and taken as sent (`fn_name` `"null"` is a name; `min_mks`
    must be a JSON number), and errors name the argument (`source_code:4: ...`).
  - A cancelled call (`notifications/cancelled`) or a client disconnect stops the call's work:
    its sandbox worker is killed, its Z3 query interrupted (also when the cancellation arrives
    just before Z3 starts searching) and the concrete checks of its sampled outputs stopped, so
    the next call is not blocked. Calls waiting for their turn wait in the event loop, so even
    many queued calls leave the transport free to read pings and cancellations. A failed call's
    Z3 terms are freed before the next call may build its own.
  - Over stdio, a request whose JSON the SDK's parser rejects (a lone surrogate escape, an integer
    of more than 4300 digits), or whose id is neither a string nor an integer, gets a JSON-RPC
    error response instead of no answer.
  - `next_steps` describe a witness whose values Z3 could not read as such, and a reference that
    raised or timed out as such (`Witness.not_returned`), not as a returned value.
- **RLVR reward** (`custodes.bench.reward.compute_rlvr_reward`), deterministic and hardened
  against reward hacking. A candidate scores 0.85 or more only if its preconditions and
  postconditions are proved equivalent to the gold spec's.
- **Benchmark** `starter_25`: 25 tasks in 5 domains, with gold specs and 75 planted traps.
  `custodes bench --evaluate-traps` is an offline self-test of the reward and the engines.
  With `--jobs N` (N > 1) each task runs in a fresh interpreter.
  - `--report-md PATH` writes a deterministic Markdown report (ADR 0027). It has the counts of
    each failure mode, every task, up to ten surviving mutants as diffs, and the versions,
    seed, limits and command of the run. It has no timings, and `SOURCE_DATE_EPOCH` fixes its
    time.
  - A suite can hold *test-suite tasks* (`"kind": "tests"`): a module, its tests and the
    failure modes planted in them, audited with `audit-tests`.
  - `--suite regression` is an offline corpus of 2 spec tasks and 5 test-suite tasks that
    covers every failure mode. CI runs it and keeps the report.
  - The table has one row per task and, under it, one line per trap (caught or missed, kind,
    reward, trap id).
  - A custom `.jsonl` suite is split into records at line feeds only. An invalid record is an
    `error:` with the file and line (`error: bad_json.jsonl:2: invalid JSON: the record is nested
    too deeply to read`), exit 2. Task and trap ids must be single lines of printable text. A
    record nested more than 64 levels deep gets that error on every Python version.
- **Optional LLM support** (the `[llm]` extra: `anthropic>=2.20.0`, `openai>=3.66.0`; install it
  with `pip install 'custodes[llm]'`, or in a checkout with `uv sync --extra llm`; the error
  without it says the same) for
  `custodes disambiguate` and `custodes bench --model`. The default model is `claude-opus-5-5`;
  `gpt*`, `o1`, `o3` and `o4` models use OpenAI. Every other feature works offline without API
  keys.
- **Python API** (`custodes.api`): `audit_paths`, `audit_source`, `audit_tests`, `diff_sources`,
  `diff_paths`, `verify_source`, `score_sources` and `disambiguate`, configured through
  `AuditConfig`.
  `cluster_specs(specs)` uses the default configuration when none is given. Work running inside
  a `custodes.cancellation.cancellation_scope` stops (`OperationCancelled`) when its token is
  cancelled, including Custodes' own concrete evaluation of clauses; a cancelled operation
  never returns a report.
- **Determinism:** seeded Z3, a fresh Z3 context per query, resource-bounded witness
  minimisation, and an input sampler whose random source is seeded from `random_seed` alone, so
  the draws do not depend on the other modules loaded in the process, and which writes no files.
  SMT-LIB files are parsed in a private Z3 context, so loading a `.smt2` file does not change the
  inputs or witnesses of anything audited after it in the same process, such as a directory audit
  or an MCP session (ADR 0019). Repeated runs give identical reports apart from timings. The
  random source draws integers of every bit size up to the range's (and the limits of
  fixed-width integer types) and floats of every binary exponent down to the subnormals, so bugs
  at 32-bit magnitudes or on underflow are reached in wide domains.
- **Sandbox worker:** it imports each module with `importlib` (`spec_from_file_location`,
  `exec_module`) as `__custodes_target__`, registered in `sys.modules` while its functions run.
  - A module inside a package is imported as `python -m pkg.mod` would import it (relative
    imports work), with its own directory also on `sys.path` and as the working directory.
  - The module runs the text Custodes decoded (an encoding declaration is rewritten to UTF-8).
  - User code gets real `sys.stdin`, `sys.stdout` and `sys.stderr` streams on `/dev/null`.
  - The worker's protocol and time limits do not use names user code can monkeypatch, and it
    restores its own recursion limit while it reports. Builtins rebound by one job are still
    seen by later jobs of the same worker.
- **Sandbox limits** (`AuditConfig`): `exec_timeout_s` and `exec_total_timeout_s` must be
  finite, above 0 and at most 31,536,000 s (`MAX_EXEC_TIMEOUT_S`); `exec_memory_mb` must be 64
  to 2**43 - 1. A configuration that bypassed validation makes the sandbox refuse to start, with
  the reason in the report.
- **Type information:** the package ships a `py.typed` marker (PEP 561), so type checkers use
  Custodes' annotations when you call its Python API.
- **Packaging:** the package is published on PyPI as `custodes` under the Apache License 2.0
  (ADR 0023). The version is declared once (`custodes.__version__`). The repository also has a
  citation file (`CITATION.cff`), a security policy, contribution guidelines, a code of conduct,
  CI on Python 3.11 to 3.15, and a release workflow that publishes to PyPI with trusted
  publishing.
- **Documentation:** a user manual (`docs/MANUAL.md`) that starts each feature from a situation
  and a small example, and a complete reference (`docs/REFERENCE.md`) with every option, status
  and rule (ADR 0021).
  - Chapter 6 of the manual covers AI coding agents such as Claude Code: why an agent's
    contracts need checking, the setup (package, project instructions, plugin), the agent's
    audit loop, what to ask the agent and how to check its work (contract first, or the agent
    writes both), a hook that audits every file Claude edits
    (`docs/examples/agent/hook/`), other agents, and how to catch an agent that changes the
    contract instead of fixing the code (`custodes diff` against the approved contract).
  - The README, the manual and the reference open with the test audit, which needs no
    contracts. The README's quickstart starts with it, the manual adds quick-start section 2.4,
    and the reference adds tutorial 3.3. Manual section 7.6 walks through
    `custodes audit-tests` on an AI agent's tests (`docs/examples/test_audit/`), and the
    agent instructions of chapter 6 include rules for tests.
  - Every file the manual shows is under `docs/examples/`. `tests/test_manual.py` runs each
    command of the manual and compares its output with the page, and checks every link of the
    user documents.
- **Requirements:**
  - Python 3.11 or newer, on Linux, macOS or Windows.
  - Core dependencies: `z3-solver`, `pydantic`, `typer`, `rich` and `mcp>=1.26.0`.
  - The optional `[llm]` extra: `anthropic>=2.20.0` and `openai>=3.66.0`.
  - Hypothesis is used only by the test suite.

### Security

- Implementations and mutants run in a resource-limited worker process, with time, memory and
  CPU limits (time limits only on Windows, and no memory limit on macOS). This sandbox is **not** a security boundary: it has no filesystem or network
  isolation. Do not audit untrusted code, and do not send untrusted code to the MCP tools.
