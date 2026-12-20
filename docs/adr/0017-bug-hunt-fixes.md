# ADR 0017: Fixes from the ground-truth bug hunt (amends ADR 0004, 0005, 0012, 0013 and 0016)

## Context
On 2026-12-18 a bug hunt checked SpecAudit's verdicts against ground truth: real Python execution
of the same code, or brute force over small bounded domains. Five areas were covered:
- clause semantics;
- Engine 4;
- Engines 1 and 3 plus the SMT-LIB2 adapter;
- Engine 2 plus the reward and the benchmark;
- contract extraction, the sandbox and the API.

Each area had an adversarial verifier that re-ran every finding in fresh processes. Writing
docs/MANUAL.md from real runs found further bugs.

The clause semantics were clean. About 6,700 clauses, 10,000 expressions and 5,500 bounded
quantified clauses agreed with Python (and with exact-real Python for Z3) in every case. 50,000
random expressions never crashed the parser. The defects were in what gets analysed and run, not
in the logic encoding.
- 23 hunt findings were confirmed and 4 refuted. With the 8 manual-writer findings, 31 items were
  fixed, each with a regression test that fails without the fix.
- An independent re-verifier then re-ran every original reproduction on the fixed tree and found
  6 regressions caused by the fixes; a follow-up round fixed them.

The unsound passes, where a bad spec or bad code passes the gate, all had one shape: the code
SpecAudit analysed or ran was not the code Python runs.
- A `global f` declared before the `def` rebinds `f`.
- `textwrap.dedent` changed whitespace-only lines inside string literals.
- An encoding declaration made the sandbox decode a module twice.
- Module-level code rebinds builtins, `f.__code__` or `globals()`.
- An unreachable bare annotation makes a name local.
- Contracts on methods, on defs inside `if`/`try` blocks, or behind a decorator variable were
  dropped silently.
- The sandbox's stub streams, and the missing `sys.modules` entry, made correct code crash only
  in the sandbox. Mutants reaching that code counted as killed, which inflated the MKS.
- `float(name)` skipped Python's rounding.
- Inlining an SMT-LIB2 `define-fun` dropped Z3's implicit `to_real`/`to_int`.
- A float proof in exact reals (`result * 3 == amount`) was false in IEEE floats, and Engine 4
  did not cross-check it.

## Decision
1. **Engine 4 cross-checks every symbolic proof by execution.** When both queries are UNSAT,
   the implementation runs in the sandbox on `min(dynamic_samples, CROSS_CHECK_SAMPLES = 50)`
   sampled valid inputs. The contract is judged by the dynamic mode's rules: a failing
   postcondition, a raise, a timeout or a wrong return type is a violation. Python is the
   reference semantics, so:
   - **A violation** makes the verdict `VIOLATED` (dynamic), with the concrete, reproducible
     counterexample. It adds a new `PROOF_CONTRADICTED` WARNING that names the likely cause: the
     float or str abstraction, a timeout, or a mismatch between the symbolic model and Python.
   - **No conclusive sample** (for example, the module cannot be loaded in the sandbox): the
     proof stands, and a new `PROOF_UNCHECKED` INFO says why.
     `VerificationReport.cross_check_samples` counts the conclusive samples.
   - **Cost:** one worker start plus sampling, about 0.35 s per proved function. The benchmark
     time is essentially unchanged.
   - This makes "the model differs from what runs" visible whenever it shows on a sampled input.
     The targeted fixes below remove the known causes.
2. **A contract is never dropped silently.** A contract Python would attach that SpecAudit does
   not audit is a per-function CRITICAL `UNSUPPORTED_SPEC` load error, named by its qualified
   name. That covers methods, nested functions, defs inside module-level
   `if`/`try`/`with`/`for`/`while`/`match` blocks, a clause decorator applied outside a decorator,
   and ambiguous or rebound decorator names. This is the same treatment as an unsupported clause
   construct. The following are now audited:
   - a module-level alias (`pre = requires`);
   - a decorator variable (`increases = ensures(...)`) that is the name's only plain binding;
   - the `try: from specaudit import ensures` / `except ImportError:` fallback idiom.

   Names bound only to another library stay foreign.
3. **Analyse exactly what runs.**
   - `Implementation.function_ast()` returns the module's own `FunctionDef` at its line, and
     `function_source` is never dedented.
   - A `global f` anywhere counts as a possible rebinding at any time.
   - Bare annotations are local bindings (PEP 526).
   - A dynamic-code screen makes a function non-symbolic (dynamic mode) when the module does any
     of the following: binds `__builtins__`; assigns attributes on `builtins`, on module-level
     functions or on dunders; calls `globals()`, `vars()`, `setattr`, `delattr`, `exec` or
     `eval`; uses `sys.modules`.
   - Self-imports, `importlib` rebinding and frame or ctypes tricks are not detected statically;
     the cross-check (1) remains for those.
4. **Float semantics (amends ADR 0004).**
   - **`float(...)` is a real conversion** with Python's rounding in the evaluator, unless its
     argument is a float literal.
   - **int-to-float overflow is modelled:** `FLOAT_OVERFLOW = 2**1024 - 2**970`. Converting an
     int of that magnitude raises `OverflowError`, so the clause is undefined, in clauses and in
     bodies.
   - **Consequence:** a spec that mixes an unbounded int with a float, such as `result == x * 0.5`
     for `x: int`, is now `VIOLATED` with a witness near 1.8e308, because Python raises there.
     The IMPL_VIOLATION message tells the user to bound such inputs.
   - Engine 4 emits `FLOAT_ABSTRACTION` whenever any float-typed subexpression of the body was
     encoded, including discarded ones (`TranslationResult.uses_reals`). Engine 2's Python
     cross-check of Real-abstracted verdicts still keys on the value and return terms only. A
     discarded float expression cannot change a result through rounding, and its one
     observable effect, int-to-float overflow, is now part of the encoding.
5. **List aliasing is modelled.**
   - **Same type:** two list parameters of the same declared type may be one object (`f(a, a)`),
     and in-place `+=` updates both.
   - **Witnesses:** an aliased counterexample is reported as such and not replayed, because the
     sandbox passes separate values.
   - **Different element types** are still assumed distinct.
6. **The sandbox runs the module as Python would (supersedes the `runpy.run_path` part of ADR
   0005).**
   - **Loading:** the worker imports the job's copy with importlib's loader
     (`spec_from_file_location` + `exec_module`, no bytecode) as `__specaudit_target__`, which
     stays registered in `sys.modules` during the job's calls. `runpy.run_path` always
     unregisters its module, so pickle, `get_type_hints` and `inspect.getmodule` failed. There is
     still no `eval`/`exec` in SpecAudit code.
   - **Encoding declarations:** a PEP 263 declaration is rewritten to `utf-8`, since the text is
     already decoded; this is the same as `compile(str)`.
   - **Packages:** a module inside a package loads the way `python -m pkg.mod` from the package
     root does. `sys.path` is the package root, then the module's own directory, so relative
     imports, absolute imports of the package and bare sibling imports all work.
   - **Streams:** user code sees real `io.TextIOWrapper` streams on `/dev/null`.
   - **Isolation:** the worker's protocol and serialisation use only functions bound before any
     user code runs, so patched builtins or `json.dumps` cannot corrupt results.
   - **Config:** `exec_*` limits are finite and bounded (`MAX_EXEC_TIMEOUT_S` = one year).
7. **SMT-LIB2 means what Z3 reads.**
   - **Conversions:** inlining a helper keeps Z3's argument conversions.
   - **Load-time check:** every expanded clause is compared with Z3's own parse of its assertion
     at load time, and a mismatch is a clear internal error instead of a silently different
     clause.
   - **`:named`:** terms are abbreviations, as in SMT-LIB 2.6.
   - **Scopes:** `push n` stores one snapshot with its level count.
8. **Smaller fixes.**
   - `solver.model_value` evaluates to a fixpoint, so str comparisons give witnesses. Inputs and
     outputs are read separately in every engine.
   - Length bounds that every sequence meets (`len(xs) >= 0`) are rewritten before a query, which
     works around a Z3 5.5 divergence.
   - Survivor advice says "fix the implementation first" when Engine 4 found a violation.
   - MKS and threshold texts compare like the numbers (`0.846` against `0.85`). Messages use
     correct singular and plural forms.
   - `AuditReport.files` lists every file an adapter read.
   - Exit code 2 holds when stderr is also a closed pipe; exit code 120 no longer occurs.
   - Control and bidi characters in user-supplied text are escaped on the CLI, and are rejected
     in bench ids.
   - Malformed suite lines give file:line errors.
9. **Quantifier variables may share a module constant's name.** Inside the body the name means the
   quantifier variable, as in a Python generator expression, so the static audit and the runtime
   check agree. This replaces the earlier error.
10. **Reward (amends ADR 0012).** For float tasks, after the sampled Python cross-check, a
    dispute search runs on up to 8 inputs that both specs accept. Z3 solves for an output that
    one spec allows and the other forbids, with result-independent parts evaluated in Python, and
    every output is confirmed in Python. It can only withdraw credit.

## Alternatives
- **Fix only the root causes, with no cross-check.** Rejected: the hunt showed that "the model
  differs from what runs" has many independent causes, and new ones are likely. The cross-check
  costs well under a second per proved function, and turns any such difference that shows on a
  sampled input into a reproducible counterexample.
- **Fail the gate when the cross-check cannot run** (for example, the module needs a dependency
  that is not installed where the audit runs). Rejected: that would be a false failure for code
  whose proof is sound. The proof stands with a visible `PROOF_UNCHECKED` note.
- **WARNING instead of CRITICAL for contracts that are not audited.** Rejected: a contract that
  cannot be audited is treated like a clause that cannot be audited. A gate that passes while
  ignoring a contract is the failure SpecAudit exists to prevent.
- **Keep `runpy.run_path`.** Rejected: no runpy API keeps the module registered during calls.

## Consequences
- Every reproduction from the hunt and the manual is fixed, as confirmed by the re-verifier.
- Verdicts change for:
  - float specs that are false in IEEE floats;
  - unbounded ints mixed with floats;
  - files with method or conditional contracts;
  - package modules that use relative imports, which now load.
- Known limits that remain:
  - The dynamic-code screen does not see self-imports or rebinding by imported modules; only the
    cross-check guards those.
  - Aliasing between list parameters of different element types is not modelled.
  - Float overflow is modelled only for int-to-float conversion. Float arithmetic that overflows
    to inf rests on the `FLOAT_ABSTRACTION` disclosure and the cross-check.
  - Namespace packages are loaded as plain directories.
  - Builtins rebound by one job are still seen by Python's import machinery in later jobs of the
    same worker.
  - A non-trivial length precondition with the same postcondition shape can still make the
    tautology check UNKNOWN.
- Audit time on small inputs rises by about 0.35 s per proved function.
