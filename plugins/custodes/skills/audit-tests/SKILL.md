---
name: audit-tests
description: Checks that a Python test suite can actually catch bugs, using Custodes (static checks with the Z3 solver, and mutation testing of the code under test). Use after writing or editing pytest or unittest tests, before saying the tests are done; when tests pass but might check nothing; when asked whether tests are good enough; and when reviewing tests an AI agent wrote. It finds tests without assertions, assertions that cannot fail, tests that mock away the code they test, swallowed exceptions, and wrong implementations that every test lets through.
---

# Audit tests with Custodes

Green tests prove nothing if they cannot fail. Custodes runs two kinds of checks on a test
suite:

1. **Static checks**, run on every test without executing it:
   - `NO_ASSERTIONS`: the test checks nothing;
   - `TAUTOLOGICAL_ASSERTION`: the assertion is always true (`len(x) >= 0`,
     `x <= 10 or x > 10`);
   - `OVER_MOCKED_TEST`: the test checks only its own mocks;
   - `BROAD_EXCEPTION_SWALLOW`: an `except Exception: pass` hides every failure;
   - `TRIVIAL_HYPOTHESIS_ASSUME`: an `assume` that rules out every input.
2. **Mutation testing**, run with a target. Custodes makes small changes to the code under
   test, called mutants (`<` becomes `<=`, `+ 1` is added, a branch is dropped), and runs the
   tests that use each function against every mutant. A *surviving* mutant is a wrong
   implementation that every test accepts. If the kill score falls below the minimum, that is
   `WEAK_TEST_SUITE`.

## When to run it

Run it every time you write or change tests, without being asked, before you report the work as
done:

- after adding or editing a test file;
- after changing code that has tests, to check the tests still catch changes to it;
- when the user asks you to review tests, including tests another agent wrote.

## How to run it

Use the MCP tool `audit_tests` (`mcp__plugin_custodes_custodes__audit_tests`). Give it the test
files you changed (`tests`) and the code they test (`target`). Paths are relative to the project
directory. The result is compact JSON:
- `passed`;
- `findings`, each with `finding_kind`, `file`, `line`, a one-sentence `reason`, and for a
  surviving mutant its `mutant_diff`;
- `functions`, with each target function's kill score;
- `next_steps`.

Without the tool, run the CLI from the project directory:

```bash
custodes audit-tests tests/test_pricing.py --target src/pricing.py --format json
custodes audit-tests tests --target src --changed-only        # only what changed since HEAD
custodes audit-tests tests --target src --base origin/main    # only what a branch changed
```

Exit codes: 0 means passed, 1 means the gate failed, 2 means a usage or internal error.

## How to fix what it finds

Work through `next_steps` in order.

- **No assertion, a tautology, a swallowed exception:** assert on the real result with an
  exact expected value (`assert apply_discount(1000, 10) == 900`). For an expected error, use
  `pytest.raises(ValueError, match="...")`.
- **Over-mocked:** call the real function. Mock only its slow or external dependencies, such
  as the network, the clock or a database.
- **A surviving mutant:** read its `mutant_diff`, for example `- percent < 0` / `+ percent <= 0`.
  Then add a test whose expected value differs between the original and the mutant. Choose an
  input where the two disagree (here `percent=0`, the boundary) and assert the exact result the
  requirement gives. One good test usually kills several mutants. Run `audit_tests` again
  afterwards.

## Rules

- **Never add a trivial assertion to silence a finding.** `assert result is not None`,
  `assert isinstance(result, int)`, `assert True`, `assert len(x) >= 0` and `assert x == x`
  check nothing. Custodes reports most of them, and they never kill a mutant.
- **Never delete, skip or loosen a test to make the audit pass,** and never mock the function
  under test. Do not suppress a finding (`# custodes: ignore[...]`) unless the test is meant
  to check nothing, such as a smoke test that only checks nothing raises. Say so in the
  comment.
- **Take expected values from the requirement, not from running the code.** A value copied
  from the current output enshrines whatever bug is there. If the requirement does not say
  what a boundary input should give, ask the user and show the mutant's input.
- **A surviving mutant may be equivalent or harmless.** If no input can tell it apart from the
  original (for example a change in dead code), say so rather than inventing a test.
- **`UNKNOWN` is not a pass.** A run that timed out or crashed, or a Z3 query that could not
  decide, is undecided. Report it as such.
- **The audit runs the tests.** Mutation testing executes the test suite in a resource-limited
  sandbox, which is not a security boundary. Only audit code you would run with `pytest`
  yourself.

## More

- [findings.md](../audit-specs/findings.md): every finding kind, what it means and what to do.
- The manual's chapter on tests:
  <https://github.com/saliAlavi/custodes/blob/main/docs/MANUAL.md#76-check-that-your-tests-can-catch-bugs>
- Every option: <https://github.com/saliAlavi/custodes/blob/main/docs/REFERENCE.md#73-custodes-audit-tests-tests_path>
