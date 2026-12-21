# ADR 0022: `custodes audit-tests` audits ordinary pytest and unittest suites

## Context
Custodes audited only specifications written as `@requires`/`@ensures` contracts or SMT-LIB2.
Most Python projects have no such contracts, but nearly all of them have pytest tests, and
AI coding agents often write tests that pass while checking nothing: no assertion, an assertion
that is always true, an `except Exception: pass` around the code under test, a test that only
checks values its own mocks were told to return. The v0.2 expansion spec (milestone 1) asks for
a command that finds these problems without any change to the user's tests, and that measures
with mutation testing whether the tests would notice a wrong implementation.

## Decision
1. **Command and API.** `custodes audit-tests PATH... [--target SRC]` reads test files
   (`test_*.py`, `*_test.py`, and any `.py` file named explicitly; `conftest.py` only for
   imports), and `custodes.api.audit_tests` returns an `AuditTestsReport`. The terminal, JSON
   and SARIF outputs follow `custodes audit` (`--format terminal|text|json|sarif`, `--output`).
   Exit codes: 0 passed, 1 the gate failed, 2 nothing could be read; 130 (Ctrl-C) and 143
   (SIGTERM) after the runs in progress were stopped and their files removed.
2. **Which functions are tests.** pytest's default rules, read statically: module-level
   functions whose names start with `test`, methods starting with `test` of classes named
   `Test*` without `__init__`, and methods starting with `test` of `unittest.TestCase`
   subclasses (also through classes of the same file). Functions decorated as fixtures, and
   classes or modules with `__test__ = False` (also assigned after the definition), are not
   tests. As in pytest, the last binding of a name counts (an assignment or import hides a
   test, and a subclass hides an inherited test by binding its name), and definitions in
   module-level `if`/`try`/`with` blocks are collected. Nothing is imported or run for the
   static checks.
3. **A new severity, `HIGH`,** between `CRITICAL` and `WARNING` (the spec names three
   levels). SARIF shows it as `error`. `custodes audit` never emits it, so its gate is
   unchanged. The test-audit gate fails on findings at or above `--fail-on` (default
   `high`); `CRITICAL` findings and load errors always fail it.
4. **Static checks.** Each check claims only what it can show from the source:
   - `NO_ASSERTIONS` (CRITICAL): the test has no reachable assertion. An assertion is an
     `assert` statement; `pytest.raises`, `pytest.warns`, `pytest.deprecated_call` or
     `pytest.fail`; a call of anything whose name starts with `assert` (`self.assertEqual`,
     `mock.assert_called_once_with`, `numpy.testing.assert_allclose`), or of `self.fail`; a
     call of a helper of the same file (function, class, or method through `self`, `cls`,
     `super()` or a base class) that contains one; a call of a nested function that contains
     one; and a `with` on a parameter (pytest's parametrized `pytest.raises`/`does_not_raise`
     idiom). The name rule applies only to code Custodes cannot read: a function of the test
     file or the project is judged by its body, so a `check_x()` of the code under test without
     an assertion is none. A skip (`raise unittest.SkipTest`) is not an assertion, and a test
     that always skips itself is not flagged. Code after `return`, `raise`,
     `continue`, `break`, `pytest.skip/fail/xfail`, `self.skipTest` or `sys.exit`, and the
     bodies of `if False:` and `while False:`, is unreachable. A Hypothesis `@given` test
     without an assertion is not flagged: it checks that the code does not raise for any
     generated input.
   - `TAUTOLOGICAL_ASSERTION` (CRITICAL): the assertion can never be false. Constant truthy
     values (`assert True`, `assert (x, "message")`), and Z3 validity of the assertion over
     *pure* operands: names, attribute chains, subscripts by constants and names, literals, and
     `len(...)`. Two tiers decide what is claimed:
     - *all values*: proved with every comparison an opaque truth value, except `x is x`,
       `isinstance(x, object)`, `len(e) >= 0` and comparisons of values known to be integers
       (`len`, Hypothesis `integers()`), which hold for every value. Example:
       `assert result or not result`, `assert len(items) >= 0`.
     - *numbers other than NaN*: proved when the operands are read as real numbers (the
       finding says so). Example: `assert x == x`, `assert x >= 0 or x < 0`. Arithmetic on
       operands that are not known integers is not translated, because float rounding makes
       `x + 1 > x` false for large floats. A real-number proof also holds for every `int`
       and every float except NaN (an assignment with infinities maps to one with large
       finite values that orders the operands the same way). When the test mentions NaN or
       reflexivity (its name or a `nan` reference), such a finding is a WARNING.
   - `BROAD_EXCEPTION_SWALLOW` (HIGH): a handler for `Exception`, `BaseException`, a bare
     `except:`, or `AssertionError` around assertions, whose body only passes, returns,
     continues, breaks, prints or logs; and `pytest.raises`/`self.assertRaises` with
     `Exception` or `BaseException` without `match=` and without using the caught exception.
     A `try` whose `else` fails the test checks that an error was raised: with a narrow
     handler that is a valid test; with a broad one it is `pytest.raises(Exception)` written
     out and stays HIGH, with a message that says it passes for any error. A swallowing
     handler used for cleanup in the `finally` of a `try` that holds the assertions is not
     flagged.
   - `OVER_MOCKED_TEST`: HIGH ("proven") when every assertion depends only on mocks the test
     made and on literals, and the test calls no production code (only mocks, patched
     targets, builtins and the test and mocking libraries). WARNING ("heuristic") when the
     test patches a target whose last name is the function the test is named after and calls
     the stand-in in its place. The finding's `details.evidence` says which. A patch that runs
     the real code (`wraps=`, a `side_effect` function, a replacement that is not inert) is no
     stand-in, nor is a name imported before the patch took effect.
   - `TRIVIAL_HYPOTHESIS_ASSUME` (HIGH): `assume(False)` (any falsy constant), or
     unconditional `assume(...)` calls that, with the bounds of `integers`, `floats`, `just`
     and `sampled_from` strategies in `@given`, Z3 proves contradictory.
   All Z3 queries go through `custodes.solver.check`; a query that ends `UNKNOWN` is a
   `SOLVER_UNKNOWN` WARNING that fails the gate (an undecided check is not a pass).
5. **Mutation testing (`--target SRC`).** Each test file (and the `conftest.py` files above
   it) is mapped to target functions by its explicit imports: `from m import f`, `import m`
   (`m.f`), and for an imported class its `__init__` plus the methods the file or its
   `conftest.py` files name as attributes (a property's setter and deleter are separate
   functions, mapped where the attribute is assigned or deleted); star imports, and
   re-exports through a package's `__init__.py`, also `from .x import *` (at most five
   steps). Relative imports in tests resolve against the test file's package (pytest's
   `prepend` mode), every import of a name counts (not only the last), and a star-imported
   name counts only where the enclosing scope does not bind it. A function or class that is
   imported but never used is not mapped; nothing is guessed across modules. The granularity
   is the test file: all tests of a file that uses a function run against its mutants (more
   tests can only kill more mutants). A target module has every name it may be imported under
   (through its packages, then through each directory up to, not including, the project root,
   with symbolic links resolved); a name is not used for mapping when two files claim it, when
   it starts with a standard-library module name, or when a directory pytest puts on
   `sys.path` for the tests (the basedir of a test file or of a `conftest.py` it loads) defines
   a *different* file under the same top-level name (that file, not the target, would be
   imported). The report names a module as the tests import it. Names only drive this static
   mapping: the runs watch files (§6). For each mapped module-level function or method, the existing
   generator (`engines.mutants.generate_mutants`) makes the mutants; the RETURN family needs
   a declared `int`, `float` or `bool` return type; `async` functions are not mutated. The
   mutant is put back into the module by replacing only the source text of the smallest
   changed node (`engines.mutants.spliced_module_source`), which keeps comments and line
   numbers: as written when that parses to the mutant (`x < 1`), else in parentheses padded
   with the newlines the old text spanned. The spliced module is re-parsed and must give
   exactly the mutant's tree (`ast.dump`), else the module is unparsed instead.
6. **Running the tests.** A `SuiteRunner` port (`runtime/base.py`) runs pytest; the adapter
   `runtime/pytest_runner.PytestRunner` starts `PYTHON bootstrap.py` per run, in its own
   process group, with `PYTHONHASHSEED=0`, no bytecode writing, Hypothesis storage in a
   temporary directory, and `-x -q -p no:randomly` before the test files. Everything else is
   set on pytest's parsed configuration after the project's options and plugins are read
   (a command-line flag breaks a project where that plugin is not loaded, or is overridden by
   `addopts`): single process for pytest-xdist, no pytest-cov, no pastebin, the audit's
   Hypothesis seed, and a private empty pytest cache directory (through `config._inicache`,
   a private pytest attribute present in pytest 7 to 9; a pytest without it stops the run
   with a usage error rather than letting it use the project's cache). The bootstrap
   (standard library and pytest only, copied into a temporary directory, so the interpreter
   running the tests needs no Custodes installation) sets `sys.path[0]` as `python -m pytest`
   would, an address-space limit (`--memory-mb`) and a CPU limit (the run's time limit plus
   30 s, per core) where the platform has them, then installs a `sys.meta_path` finder, kept
   first even when pytest inserts its assertion rewriter, that watches the target files: for
   a module name whose last part is a target file's stem it asks the other finders where the
   name resolves, and only when that is a target file does it record the import and, for the
   mutated file, serve it with a loader that runs the mutant's text in place of the file's.
   That loader is of the same class as the one found (a subclass of it that reads the
   mutant's text; pytest's rewriter is replaced by a plain file loader), so a project's own
   path hooks keep working; a loader that is not a source-file loader cannot be served, and
   the mutant is `UNKNOWN`. The module's `__file__`, tracebacks, line numbers and `linecache`
   entry show the mutant under the original path, its bytecode is never read or written, and
   package data next to it is read as usual. A name that resolves
   elsewhere (the standard library, a test helper) is never touched, so no module is
   shadowed. User files are never modified: each run has its own `TMPDIR` and pytest
   `--basetemp`, and report and log files that the project's pytest options name are
   written into the run's directory (also `--debug`). A run that exceeds its time limit is
   killed with its process group and every process that carries the run's environment token
   (Linux, best effort); Ctrl-C and SIGTERM kill all running runs, drop the queued ones and
   remove their directories. Each run holds the read end of a pipe whose write end only
   Custodes has: when Custodes dies, even by SIGKILL, the run kills its own process group.
   - Time limits: the baseline gets `--test-timeout` (300 s); each mutant run gets
     `min(--test-timeout, max(10 s, 3 × baseline + 5 s))`, so a mutant that loops is cut off
     soon after the time the tests normally need.
   - The mapped tests first run on the original code (the baseline). If they fail, time
     out, are all skipped, or never import the module's file, its functions are not
     mutation-tested and the gate fails with the reason.
   - Per mutant: exit status 1 (a test failed) with no collection error, in a run that
     imported the mutated file, is `KILLED`, with the first failing test; 0 with the file
     imported is `SURVIVED`; a time-out, a crash, a collection error (also with
     `--continue-on-collection-errors`), any other status, or a run that did not import the
     mutated file is `UNKNOWN`, never killed. A test that pytest-timeout stops is a time-out,
     not a failure.
   - After all mutants, each baseline runs once more (the control). If it no longer passes,
     the tests depend on state that earlier runs left behind, so no failure is evidence
     about a mutant: the function is not tested and the gate fails. Runs in parallel
     (`--jobs` > 1) share the project directory as their working directory; tests that
     write files there can disturb each other, which the control does not catch in every
     case, so the documentation asks for tests that keep to their temporary files.
   - Each target function gets a kill score `killed / (killed + survived)`. Below
     `--min-mks` it gets a `WEAK_TEST_SUITE` finding listing the surviving mutants. The gate
     fails on that, and on `UNKNOWN` mutants that could bring the score below the minimum (as
     in ADR 0011).
   - `--target` that no test file imports from fails the gate: the mutation check that was
     asked for did not happen. `--no-mutation`, or no `--target`, runs only the static checks,
     and the report says so.
7. **Suppression.** `# custodes: ignore[KIND, ...]` (or `# custodes: ignore` for every kind)
   on the finding's line, a decorator line, the `def` line(s) or a comment line before the
   first statement of the body moves a finding to the report's `suppressed` list: reported
   (in SARIF with an `inSource` suppression), not part of the gate. This is not in the v0.2
   spec; without it a deliberate smoke test could only be silenced by changing the test.
8. **Names.** No class in `src/` starts with `Test`, so pytest never tries to collect a
   report model imported into a test module (`AuditTestsReport`, `AuditedTest`, ...).

## Alternatives
- **Run mutants by editing the user's files.** Simple, but a crash leaves a mutated file
  behind, and two runs cannot share a checkout. Rejected.
- **Put a mutated copy first on `sys.path`.** Fails for packages: `pkg.mod` is found through
  `pkg.__path__`, and editable installs use their own finders. The meta path finder takes
  precedence over all of them.
- **Count time-outs and collection errors as kills**, as many mutation tools do. The v0.2 spec
  asks for `UNKNOWN`, and Custodes never counts an undecided result as evidence.
- **Unparse the whole module for every mutant.** Correct, but it moves every line below the
  mutation and drops comments, so tracebacks and the "killed by" test point at the wrong
  lines. Kept as the fallback.
- **Pass `--no-cov`, `-n 0`, `-p no:cacheprovider` on the command line.** Each breaks some
  projects (the flag is unknown when the plugin is not installed; `-p no:cacheprovider`
  breaks plugins and `addopts` that use the cache), and an `addopts` entry can override it.
  Setting the parsed configuration of the loaded plugins avoids both.
- **Flag every `@given` test without `assert`.** That would flag legitimate "does not raise"
  property tests; the spec lists Hypothesis checks as assertions.

## Consequences
- A survivor may be an equivalent mutant (one that behaves like the original); test-based
  mutation testing cannot tell. The report says so; Z3 equivalence for functions that the
  existing encoder supports is a possible follow-up.
- A test that starts its own subprocess (for example `subprocess.run([sys.executable, ...])`)
  runs the code from disk, not the mutant, so mutants of code that runs only there survive.
- `audit-tests --target` runs the user's test suite with the user's permissions; the limits
  above are not a security boundary (SECURITY.md).
- Mutation testing is slow: one pytest run per mutant. `--max-mutants` and `--jobs` bound it.
- In a mutant served for pytest's assertion rewriting, an `assert` fails with a plain
  message (the kill is still recorded). Output files of plugins other than those named in
  §6 are not redirected.
- Tests whose outcome depends on randomness that Custodes cannot fix (a Hypothesis profile a
  `conftest.py` loads with `derandomize=False`) can make kill results vary between runs.
