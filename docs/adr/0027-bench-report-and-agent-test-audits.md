# ADR 0027: The benchmark report, test-suite tasks and the `audit_tests` MCP tool

## Context
Milestone 5 of the v0.2 expansion spec has three parts:
- a Markdown report of a benchmark run that a paper, an issue or a CI job can keep;
- a small offline corpus that checks every failure mode in CI;
- the test audit for coding agents: an MCP tool and the plugin's instructions.

Four constraints shape the decisions:
- every verdict must still come from a real Z3 query, AST check or run;
- `UNKNOWN` must never pass;
- the report must be deterministic;
- nothing may need the network or the `[llm]` extra.

Before this change, a benchmark task was a spec task only. A spec's result was a reward with a
gate failure, so the benchmark could not say *how* a spec fell short beyond the gate. Tests were
not part of the benchmark at all. The four MCP tools took source text, which suits a contract on
one function but not a test suite: tests need their project (its `conftest.py`, its packages,
its interpreter) to run.

## Decision
1. **Failure modes are read off the engines' results** (`bench/failure_modes.py`), never
   computed anew.
   - **A spec:**
     - its gate failure, or `UNKNOWN` for an undecided gate check;
     - `IMPL_VIOLATION` when Engine 4 found a counterexample;
     - `WEAK_SPEC` when the kill score is below `min_mks`;
     - `PRECONDITION_DISAGREEMENT` and `POSTCONDITION_DISAGREEMENT` for proved differences
       from the gold spec;
     - `UNKNOWN` for each question that stayed undecided: an unknown verification or
       equivalence, or unknown mutants that could bring the kill score below `min_mks`.
   - **A test suite:** every finding kind of its `audit-tests` report (`SOLVER_UNKNOWN` is
     `UNKNOWN`), and `UNKNOWN` when unknown mutants could hide a low kill score.

   A spec or suite can show several modes. The report always lists the seven modes the spec
   names (`VACUOUS_PRECONDITION`, `TAUTOLOGICAL_POSTCONDITION`, `WEAK_SPEC`,
   `TAUTOLOGICAL_ASSERTION`, `NO_ASSERTIONS`, `OVER_MOCKED_TEST`, `UNKNOWN`), with zero
   counts, and then any other mode that occurred.
2. **`bench/reward.score_spec`** returns the reward with the failure modes and the first
   three surviving mutants (`MutantExample`, with the witness). `compute_rlvr_reward` keeps
   its signature and returns `score_spec(...).reward`, so no reward changes.
3. **Test-suite tasks** (`"kind": "tests"` in a suite file, `TestSuiteTask`) hold a target
   module (or the modules of one package directory), its test files, and the planted modes.
   `evaluate_test_task` writes them into a temporary project and runs the real `audit-tests`
   with mutation testing. A task is caught when every planted mode is found, or, with nothing
   planted, when the audit passes. Any mode found beyond the planted ones is reported, not
   hidden. Test-suite tasks run one after another after the spec tasks. They are not scored
   with `--model`, because the model writes specs, not tests, and the report says how many
   were skipped.
4. **`custodes bench --report-md PATH`** (`reporting/markdown.py`) writes these sections:
   - the verdict;
   - the failure-mode table;
   - every task;
   - up to ten surviving mutants, picked round-robin across specs and suites, so that one
     weak spec cannot fill the list. Each is a diff in a fence longer than any backtick run
     inside it, with the witness for specs;
   - the reproducibility table: the command, the Custodes, Python, `z3-solver` and pytest
     versions, the platform, the seed, the limits and the sandbox mode.

   The report has **no timings**, so the same inputs and versions give the same bytes. The
   time comes from `SOURCE_DATE_EPOCH` when it is set (the reproducible-builds convention); a
   value that is not a whole number is a usage error. Table cells escape `|` and pick a code
   span delimiter longer than any backtick run inside. The path is checked before the run, and
   a report that cannot be written is exit 2.
5. **`bench/datasets/regression.jsonl`** is the offline CI corpus. It has 2 spec tasks with a
   trap of every kind, and 5 test-suite tasks: a good suite, and one each with no assertion,
   a tautological assertion, a mock in place of the tested code, and one loose comparison.
   CI runs it with `--evaluate-traps --report-md` on Python 3.11 and keeps the report.
6. **The MCP tool `audit_tests`** takes paths in the project (`tests`, `target`,
   `project_root`, `python`, `max_mutants`, `changed_only`/`base`), unlike the four contract
   tools.
   - **Paths.** The server passes absolute paths to `api.audit_tests`; changing the working
     directory would affect every thread of the server. With `project_root`, the result's
     paths come back relative to it. This covers fields, messages and diff headers, by
     stripping the root prefix from every string.
   - **The result** is built by `mcp_test_audit.py`, a pure module. It holds:
     - the report's own `passed` and `failure_reasons`;
     - one flat entry per finding, with `finding_kind`, `severity`, `file`, `line`, `test`, a
       one-sentence `reason`, a `fix`, and a `witness` or, for `WEAK_TEST_SUITE`, the first
       survivor's `mutant_diff`;
     - the kill score of each target function, with up to five surviving and five undecided
       mutants;
     - `next_steps`, in this order: unreadable files, gate findings (CRITICAL first),
       untested functions, survivors, undecided mutants that matter, warnings.
   - **The one-sentence reason** is the message up to the first sentence end outside a code
     span. The rest is the `fix`, or, when the message has none, a fix for the finding kind.
   - **Interpreter hint.** When the tests could not run and no `python` was given, the step
     says how to name the project's interpreter. Under the plugin, the server runs in uvx's
     environment, which lacks the project's dependencies.
   - **Annotations.** The tool runs the project's tests, so, like the other tools that run
     code, it claims nothing about its effects (`read_only_hint=False`).
   - **`libraries`.** `audit_python_spec` gains a `libraries` argument (ADR 0026), deferred
     from milestone 4.
7. **The plugin's `audit-tests` skill** tells Claude three things:
   - audit the tests it writes or changes, before it says they are done;
   - kill each surviving mutant with a test whose expected value, taken from the requirement,
     differs between the original and the mutant;
   - never add an assertion that holds for both, never delete, skip or loosen a test, and
     never mock the code under test.

   The server's instructions carry the same rules, so that agents without the plugin get them
   too.

## Alternatives
- **A separate report command** that reads a JSON report. This was rejected: the Markdown must
  record the configuration and versions of the run that produced the numbers, and a second
  command could pair a report with the wrong environment.
- **Timings in the report.** Rejected, because they break byte-identical output. The terminal
  and JSON reports keep them.
- **Test-suite tasks scored with a reward.** Rejected: there is no gold test suite to compare
  with, and the expansion spec asks whether the planted failure modes are found. That is a
  yes or no.
- **Taking test sources as strings in the MCP tool**, like the other tools. This was rejected:
  a test suite depends on its project's files and interpreter, and copying them into a
  scratch directory would audit a different suite.
- **Changing the server's working directory** to the project, so that paths come back as
  given. Rejected, because the working directory is process-wide and the server keeps other
  requests in flight.

## Consequences
- **Determinism.** `custodes bench --report-md` gives byte-identical reports for the same
  command and versions. The test suite checks this with `--jobs 1` and `--jobs 2`.
- **The corpus runs in CI.** A change that stops a planted mode from being reported fails the
  `regression` job.
- **Cost.** The corpus takes about 100 s, most of it in mutation testing of the five suites.
- **What agents get.** An agent receives one compact JSON result per test audit, with the
  work in order. Its paths are the ones it used.
- **Untested here.** A Claude Code session that uses the tool and the skill has not been
  tested. The tool is tested through the MCP SDK's client with real pytest runs.
- **Interpreter.** The tool needs pytest in the interpreter that runs the tests. With the
  default (the server's own interpreter), the project's dependencies may be missing. The step
  for an untested function then says so.
