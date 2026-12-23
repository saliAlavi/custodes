# Custodes architecture

Custodes checks *specifications* (Python `@requires`/`@ensures` contracts or
SMT-LIB2 assertions) for vacuity, weakness and intent drift, and checks
implementations against them.  Every verdict comes from a real Z3 query or a
real sandboxed execution; nothing is mocked.

`SPECS.md` is the product specification.  This document is the engineering
contract: module boundaries, public APIs and the exact semantics every module
must agree on.  Decisions that deviate from or refine `SPECS.md` are recorded in
`docs/adr/`.

## 1. Layers

```
interfaces      cli.py · mcp_server.py · mcp_test_audit.py · reporting/terminal.py
                reporting/sarif.py · reporting/markdown.py
   │                     (parse arguments, render output; no analysis logic)
   ▼
application     api.py (audit/diff/verify/score use cases) · bench/runner.py · bench/reward.py
   │            bench/failure_modes.py
   │            testaudit/suite.py · testaudit/mutation.py (the audit-tests use case)
   │                     (compose engines, build reports)
   ▼
domain          ir/ (schema, parser, evaluator, z3_encoder) · engines/ · solver.py
                testaudit/ (discovery, assertions, logic, mocks, checks, mapping)
                reporting/models.py · config.py · errors.py
   ▲                     (pure logic; Z3 is used as a math library)
   │ ports (Protocols): adapters.base.SpecAdapter · runtime.base.FunctionExecutor
   │                    runtime.base.SuiteRunner
infrastructure  adapters/python_adapter.py · adapters/smtlib_adapter.py
                runtime/sandbox.py + runtime/worker.py · llm/generator.py
                runtime/pytest_runner.py + runtime/pytest_bootstrap.py · runtime/processes.py
                runtime/capabilities.py · runtime/windows_job.py (Windows only)
```

Rules: dependencies point downward/inward only; `custodes/__init__.py` and
`contracts.py` import nothing heavy (no `z3`), because user modules import them
at runtime and the sandbox worker must start fast.  Engines receive a
`FunctionExecutor` as an argument; only `api.py`, `bench/` and tests construct
`SubprocessExecutor` (composition roots).  Likewise `testaudit/` receives a `SuiteRunner`;
only `api.audit_tests` and tests construct `PytestRunner`.  Nothing in `testaudit/` imports
or runs the user's code itself.

## 2. Module map

| Module | Responsibility (one sentence) |
|---|---|
| `errors.py` | Exception hierarchy (`CustodesError` and subclasses; `OperationCancelled`, a `BaseException`; `OutputClosedError` for a closed stdout). |
| `cancellation.py` | Cooperative cancellation: `CancellationToken`, context-local scope; interrupts Z3, kills sandbox workers, stops clause evaluation (ADR 0015 §6, ADR 0016 §1). |
| `config.py` | `AuditConfig`: validated, immutable engine parameters, and their bounds (`MAX_TIMEOUT_MS`, `MAX_SEED`, `MAX_EXEC_TIMEOUT_S`, `MIN_EXEC_MEMORY_MB`/`MAX_EXEC_MEMORY_MB`). |
| `solver.py` | Seeded, time-limited Z3 queries (length bounds every sequence meets folded first); model → Python value conversion. |
| `contracts.py` | `@requires`, `@ensures`, `@invariant`, `@spec_meta` decorators (metadata; optional runtime checks). |
| `ir/schema.py` | Typed IR: `TypeInfo`, `Expr` nodes, `Clause`, `SpecIR`, `Implementation` (with `function_ast()`), `FunctionUnit`. |
| `ir/parser.py` | Safe Python-`ast` → typed IR (grammar + typing rules below); `has_lone_surrogate`. |
| `ir/evaluator.py` | Concrete evaluation of IR with Python semantics (runtime checks, dynamic modes). |
| `ir/module_scope.py` | Static module-level facts: what names a module binds or declares `global`, which decorators (imports, aliases, decorator variables) are Custodes' or a contract library's (icontract, deal) or unresolved, and the dynamic code that may rebind names at run time. |
| `ir/z3_encoder.py` | IR → Z3 terms with well-definedness (int → float overflow: `FLOAT_OVERFLOW`); spec encoding; loop-free function → Z3 (SSA, list-parameter aliasing). |
| `engines/search.py` | Witness search: unbounded Z3 query, then the exact bounded-quantifier retry (ADR 0007). |
| `engines/_common.py` | Private helpers shared by the engines (witness sizes, message wording, the `FLOAT_ABSTRACTION` text, sort tests); decides no verdict. |
| `engines/vacuity.py` | Engine 1: vacuity, consistency, tautology, redundancy, under-specification, partiality. |
| `engines/sampling.py` | Boundary + Z3-guided + seeded pseudo-random generation of valid inputs (ADR 0014). |
| `engines/mutants.py` | Deterministic AST mutant generation; `spliced_module_source` puts a mutant into the module's own text (comments and line numbers kept). |
| `engines/mutation.py` | Engine 2: symbolic/dynamic mutant classification and MKS. |
| `engines/equivalence.py` | Engine 3: pairwise spec diff, clustering, disambiguation questions. |
| `engines/verifier.py` | Engine 4: symbolic proof (cross-checked by execution) or dynamic bounded check of an implementation. |
| `runtime/base.py` | `FunctionExecutor` port and `ExecutionJob`/`ExecOutcome` models; `SuiteRunner` port and `ServedModule`/`SuiteRunJob`/`SuiteRunOutcome` models (ADR 0022). |
| `runtime/sandbox.py` | `SubprocessExecutor`: runs functions in a resource-limited worker process. |
| `runtime/worker.py` | The worker process entry point (`python -m custodes.runtime.worker`); imports each job's module with `importlib` as `__custodes_target__`. |
| `changes.py` | Incremental runs (ADR 0025): `changed_files(base, cwd=)` asks git (argument lists, no shell) which files changed since `HEAD` or the merge base of a ref, as a `ChangedFiles` set; failures are `ChangeSetError`. |
| `runtime/capabilities.py` | Sandbox modes (ADR 0024): detects the platform's `PlatformFeatures`, picks the strongest `SandboxMode` (`linux-rlimit`, `posix-basic`, `subprocess-timeout`) or checks a requested one, and gives its `SandboxCapabilities` and warnings. |
| `runtime/processes.py` | Process containment shared by the sandbox and the pytest runner: `start_contained` / `ContainedProcess` (a new session and `killpg` on POSIX; a job object, else `taskkill /T`, on Windows), `wait_for_exit`, `kill_marked_processes` (environment-token scan, Linux), `signal_name`. |
| `runtime/windows_job.py` | Windows job objects through `ctypes` (`Job`: kill-on-close, assign, terminate); imported only on Windows. |
| `runtime/pytest_runner.py` | `PytestRunner`: runs pytest on test files in fresh, resource-limited interpreter processes, watching which target files they import and running a mutant's text in place of its file. |
| `runtime/pytest_bootstrap.py` | The script those processes run (standard library and pytest only): watches the target files' imports and serves a mutant from memory under its original path, runs pytest, writes a result file. |
| `testaudit/discovery.py` | Which functions of a test file are tests (pytest's default rules, from the AST); import tables; test-file discovery and PEP 263 reading. |
| `testaudit/assertions.py` | Reachable statements of a test and what counts as an assertion (`assert`, `raise`, `pytest.raises`, `self.assert*`, mock `assert_*`, checker calls, helpers, also imported from the project's files). |
| `testaudit/logic.py` | Z3 translation of pure assertion expressions: always-true checks (`all values` / `numbers` tiers) and contradictory assumptions. |
| `testaudit/mocks.py` | Which values of a test come from mocks and which calls run production code (`MockAnalyser`). |
| `testaudit/checks.py` | The five static checks of one test file, as findings, with `# custodes: ignore[...]` suppression. |
| `testaudit/mapping.py` | Target modules under `--target` and the explicit imports that map test files to target functions. |
| `testaudit/mutation.py` | Mutation testing of the mapped functions (baseline, mutants, control run, KILLED/SURVIVED/UNKNOWN, MKS, `WEAK_TEST_SUITE`). |
| `testaudit/suite.py` | The `audit-tests` use case: discovery, static checks, mapping and mutation testing into an `AuditTestsReport`. |
| `adapters/base.py` | `SpecAdapter` protocol and the suffix → adapter registry. |
| `adapters/python_adapter.py` | Static extraction of `FunctionUnit`s from Python source (decorators/docstrings); a contract it does not audit is a load error. |
| `adapters/library_contracts.py` | Reads one icontract or deal decorator (a lambda) as a clause text in Custodes' grammar, or explains why it cannot (ADR 0026). |
| `adapters/smtlib_adapter.py` | Import of SMT-LIB2 spec files in Custodes' convention (other tools' VCs need translating; ADR 0015 §9). |
| `api.py` | Application use cases: `audit_*` (including `audit_tests`), `diff_*`, `verify_*`, `score_*`. |
| `bench/schema.py` | Benchmark task, trap and `RewardBreakdown` models; test-suite tasks (`TestSuiteTask`) and their results; failure modes and surviving-mutant examples on every result. |
| `bench/reward.py` | Deterministic RLVR reward (with a Python cross-check when floats or reference timeouts are involved, and a dispute search for float tasks); `score_spec` also returns the scored spec's failure modes and first surviving mutants. |
| `bench/failure_modes.py` | Which failure modes a scored spec or an `audit-tests` report shows (`VACUOUS_PRECONDITION`, `WEAK_SPEC`, `NO_ASSERTIONS`, ..., `UNKNOWN`), read off the engines' results; no Z3 (ADR 0027). |
| `bench/runner.py` | Benchmark execution and metric aggregation; a suite file holds spec tasks and test-suite tasks (`load_corpus`), and a test-suite task is audited with `audit-tests` in a scratch project. |
| `llm/generator.py` | Optional multi-sample spec generation (Anthropic/OpenAI). |
| `reporting/models.py` | All result/report models (`Finding`, `Witness`, engine reports, `AuditReport`, `AuditTestsReport`, `SandboxReport`: how code that ran was isolated, ADR 0024), the CI verdicts (`AuditReport.failure_reasons` / `passed`, ADR 0009) and the message helpers `score_texts`, `agree`, `counted`. |
| `reporting/terminal.py` | Rich terminal rendering; the CLI consoles escape terminal control characters (`escape_controls`). |
| `reporting/sarif.py` | SARIF 2.1.0 export. |
| `reporting/markdown.py` | The deterministic Markdown benchmark report of `bench --report-md`, and the provenance it records (versions, seed, limits, command, `SOURCE_DATE_EPOCH`) (ADR 0027). |
| `cli.py` | Typer CLI (`custodes audit|audit-tests|diff|disambiguate|bench|mcp`). |
| `mcp_server.py` | MCP stdio server exposing five tools (ADR 0006, ADR 0015, ADR 0027). |
| `mcp_test_audit.py` | The agent-facing summary of an `audit-tests` report (`AuditTestsResult`: flat findings with a one-sentence reason and a fix, survivors, ordered `next_steps`); no MCP SDK, no Z3. |

## 3. Shared semantics (all modules MUST agree)

### 3.1 Types

| Python | `TypeInfo` | Z3 sort |
|---|---|---|
| `int` | `INT` | `IntSort()` |
| `float` | `REAL` | `RealSort()` (rounding, `inf`, `nan` abstracted; the `OverflowError` of int → float conversion is modelled, §3.2; reports flag `uses_real_abstraction`) |
| `bool` | `BOOL` | `BoolSort()` |
| `str` | `STR` | `StringSort()` |
| `list[T]` (scalar T) | `seq_of(T)` | `SeqSort(sort(T))` |

### 3.2 Expression semantics

The parser (`ir/parser.py`) is the reference for which expressions exist and
what type they have.  Mixed `int`/`float` operands are left implicit in the IR;
the encoder promotes the `int` side with `ToReal` (and models the overflow of
that conversion, below), the evaluator uses native Python arithmetic.

Every expression has a **value** and a **definedness** condition (`defined` is
false exactly when Python evaluation would raise).  Encoder (`Encoded(value,
defined)`) and evaluator (raises `EvaluationError`) MUST agree on both.

| Node | Value (Z3) | Defined |
|---|---|---|
| `Const` int/bool/float/str | `IntVal`, `BoolVal`, `RealVal(repr(v))`, `solver.string_val(v)` | true |
| `Name` | symbol from the environment | true |
| `neg` | `-a` | `da` |
| `not` | `Not(a)` | `da` |
| `add` | numbers: `a+b`; `str`/`list`: `Concat(a,b)` | `da ∧ db` |
| `sub`, `mul` | `a-b`, `a*b` | `da ∧ db` |
| `pow` (`a ** k`, `k` an int literal 0..16) | product of `k` copies of `a` (`1` for `k = 0`) | `da` |
| `div` | `ToReal(a)/ToReal(b)` | `da ∧ db ∧ b≠0` |
| `floordiv` int | `If(b>0, a/b, (-a)/(-b))` (Z3 `/` on Int is Euclidean) | `da ∧ db ∧ b≠0` |
| `floordiv` real | `ToReal(ToInt(a/b))` (`ToInt` = floor) | `da ∧ db ∧ b≠0` |
| `mod` | `a - b*floordiv(a,b)` (sign of divisor, as Python) | `da ∧ db ∧ b≠0` |
| `Compare` chain `a₀ op₁ a₁ op₂ a₂ …` | `And(c₁, c₂, …)` | `d₀ ∧ d₁ ∧ (c₁ ⇒ d₂) ∧ (c₁∧c₂ ⇒ d₃) …` |
| `in` / `notin` | `Contains(b, a)` (str) / `Contains(b, Unit(a))` (list); `notin` negates | `da ∧ db` |
| `BoolOp and` | `And(v…)` | `d₁ ∧ (v₁ ⇒ d₂) ∧ (v₁∧v₂ ⇒ d₃) …` |
| `BoolOp or` | `Or(v…)` | `d₁ ∧ (¬v₁ ⇒ d₂) ∧ (¬v₁∧¬v₂ ⇒ d₃) …` |
| `implies(a,b)` | `Implies(a,b)` | `da ∧ (a ⇒ db)` (short-circuit) |
| `iff(a,b)`, `xor(a,b)` | `a == b`, `Xor(a,b)` | `da ∧ db` |
| `IfExp` | `If(c, t, e)` | `dc ∧ If(c, dt, de)` |
| `abs` | `If(a<0, -a, a)` | `da` |
| `min(a,b,…)` / `max` | left fold `If(b<acc, b, acc)` / `If(b>acc, b, acc)` (first wins on ties) | all `dᵢ` |
| `len` | `Length(a)` | `da` |
| `int(x)` (float) | `If(x>=0, ToInt(x), -ToInt(-x))` (truncation) | `dx` |
| `float(x)` | `ToReal(x)` for an int `x`; identity for a float-typed `x` | int `x`: `dx ∧ -FLOAT_OVERFLOW < x < FLOAT_OVERFLOW`; else `dx` |
| `Subscript` list | `nth(xs, k)` with `k = If(i>=0, i, Length(xs)+i)` (z3py `xs[k]`) | `dxs ∧ di ∧ -Length(xs) ≤ i < Length(xs)` |
| `Subscript` str | `SubString(s, k, 1)` (NOT z3py `s[k]`, which is a `Char`) | same bound |
| `forall("i",lo,hi,body)` | `ForAll(i, Implies(lo≤i<hi, body))` | `dlo ∧ dhi ∧ ForAll(i, Implies(lo≤i<hi, dbody))` |
| `exists("i",lo,hi,body)` | `Exists(i, And(lo≤i<hi, body))` | as `forall` |

`implies` is deliberately short-circuit (it is logic, not a Python call); the
evaluator matches this.  Quantifier bodies are evaluated for every index in the
range (no short-circuit) by the evaluator, matching the definedness formula.
The `and`/`or`/comparison-chain definedness is built right-nested
(`d₁ ∧ (g₁ ⇒ (d₂ ∧ (g₂ ⇒ …)))`), which is equivalent and linear in size.

`float(e)` stays a `Call(REAL, "float", [e])` node unless `e` is a float
literal: any other float-typed value, a float-declared name included, may hold
a native `int` at run time.  The evaluator runs Python's `float()` on it
(rounding beyond 2**53, `OverflowError` from `FLOAT_OVERFLOW` on, which makes the
clause undefined there); the encoder reads it as `ToReal` of an `Int` term and as
the identity on a `Real` term.

**int → float overflow** (ADR 0004, ADR 0017).  Python's `float(n)` raises
`OverflowError` exactly when `|n| >= FLOAT_OVERFLOW = 2**1024 - 2**970`
(`z3_encoder.FLOAT_OVERFLOW`).  The encoder conjoins `-FLOAT_OVERFLOW < n <
FLOAT_OVERFLOW` to the definedness wherever Python certainly converts an `int`
`n`: `float(n)`, and `n op y` (`op` one of `+ - * / // %`, not `**`) where `y` is
certainly a Python float: a float literal, `float(...)`, a true division, float
arithmetic with such an operand (`**`: such a base), `abs` or unary sign of such
a value, or `min`/`max` or a conditional all of whose candidates are such values
(not a float-typed name or list element, which may hold an `int`; `int / int`
divides exactly).  Function bodies are encoded by the same code, so the translator
follows the same rule.

**Quantifier variables.**  The variable of `forall`/`exists` (a string literal,
NFKC-normalised like a Python identifier) is bound in `body` only, not in `lo`
and `hi`.  It may share its name with a module constant, which it shadows inside
the body (as the variable of a generator expression does); the static audit and
the runtime check (§4.3) read the clause the same way.  Shadowing a parameter, a
reserved name (`result`, the logic, quantifier and builtin functions) or an
enclosing quantifier variable is a `SpecTypeError` ("quantifier variable `X`
shadows an existing name").

Limits and abstractions (all deliberate, all tested):

* `pow`: the evaluator uses Python's `**` (so float rounding and
  `OverflowError` match Python); the encoder uses the exact product.  Float
  `**`, float arithmetic overflowing to `inf`, `int / int` quotients too large
  for a float and the conversion of a native `int` held by a float-typed value
  are part of the Real abstraction (ADR 0004, ADR 0008); such clauses contain a
  REAL node, so `uses_real_abstraction` is true and `FLOAT_ABSTRACTION` is
  reported (its text, shared by all engines, is
  `engines._common.FLOAT_ABSTRACTION_NOTE`).
* A clause whose text, string literal or `str` module constant contains a lone
  surrogate (U+D800..U+DFFF; not valid Unicode, so it can be neither encoded for
  Z3 nor reported as JSON) is `UnsupportedExpressionError` (e.g. "the module
  constant `S` contains a lone surrogate (U+D800..U+DFFF), which is not valid
  Unicode text and cannot be analysed or reported"); `parser.has_lone_surrogate(text)`
  is the test.  The Python adapter reports it as a per-function load error and
  leaves such constants out of `Implementation.constants`.
* The parser rejects expressions nested deeper than `MAX_EXPRESSION_DEPTH = 32`
  (`UnsupportedExpressionError("expression is too deeply nested to analyse")`),
  independent of the caller's stack depth and of the platform; everything
  accepted round-trips through JSON, also under pydantic-core's Windows
  serialiser limit of 99 nested values (ADR 0028).  The translator reports statement nesting deeper than
  `MAX_STATEMENT_DEPTH = 100` as not symbolic.
* Z3 strings hold code points up to U+2FFFF (`solver.MAX_Z3_CHAR`).  A literal
  with a larger character is `UnsupportedExpressionError`; symbolic results
  about `str` values hold for strings over that alphabet.  Engines 1 and 4 state
  this with a `STRING_ABSTRACTION` INFO finding whenever a verdict involves `str`
  (`SpecIR.uses_string_abstraction`, ADR 0009).
* An `int` literal (or inlined module constant) with more decimal digits than
  `sys.get_int_max_str_digits()` is `UnsupportedExpressionError`; such
  `domain_bounds` are `SpecParseError`.
* The evaluator stops a quantifier over more than `MAX_QUANTIFIER_RANGE`
  indices (nested quantifiers share one budget) with `EvaluationLimitError`: a
  resource limit, i.e. *unknown*, never a violation.  The encoder has no range
  limit.

### 3.3 Clause semantics ("an evaluation error is a violation")

A Python clause **holds** iff it is defined and true: `holds(c) = d_c ∧ v_c`.
Hence `P(x) = ⋀ holds(preᵢ)` and `Q(x, r) = ⋀ holds(postⱼ)`; an input on which
a precondition raises is invalid, and an output on which a postcondition raises
is rejected.  SMT-LIB2 clauses are total (`defined = true`).

`@spec_meta(domain_bounds={"n": (lo, hi)})` adds the *domain constraint*
`D(x) = ⋀ lo ≤ n ≤ hi`, which is conjoined to **every** query about the spec
(it restricts the universe, it is not a precondition clause).

### 3.4 Implementation semantics

A loop-free function body is translated (SSA, `z3_encoder.translate_function`)
to `TranslationResult(symbolic=True, value=F(x), returns=R(x))`, where `R(x)`
holds iff the call returns normally with a value of the declared return type
(no exception, no `raise`, no failed `assert`, no reaching the end without
`return`, no read of an unbound local).  `value` is meaningful only where `R`
holds.  Anything outside the supported statement subset yields
`TranslationResult(symbolic=False, reason="<line N: why>")`.

**The function that runs.**  A translation describes the `def` it reads, so it is
not symbolic when something else may run under the function's name or change
what the names it uses refer to (`ir/module_scope.py`, shared with the Python
adapter):

* a module-level binding of the name after the `def`, or a possible one by
  `from m import *` ("`f` is rebound at line N after its definition, so the
  function that runs may not be this one");
* a `global f` declaration in any function, whatever its line: that function
  may rebind `f` whenever it runs ("`f` is declared `global` at line N in a
  function, which may rebind it whenever it runs, …"; a declaration below the
  `def` counts as a later binding and gets the message above);
* a decorator that is not a Custodes contract decorator, or a call of a builtin
  the module binds (or may bind through a star import);
* *dynamic code* anywhere in the module (`ModuleScope.dynamic_code`): binding
  `__builtins__` or assigning one of its items; assigning or deleting an
  attribute of `builtins` (or an alias of it), of `__builtins__` or of a
  module-level function (`f.__code__ = …`), or any dunder attribute; calling
  `globals`, `vars`, `setattr`, `delattr`, `exec` or `eval` (also as
  `builtins.X`), or `locals()` at module level; using or importing
  `sys.modules`.  Reason: "line L: the module calls `globals()` (line N), which
  can change at run time what `f` or the names it uses refer to".  Globals such
  code may write (`globals()["K"] = …`, `setattr(<module>, "K", …)`, attribute
  stores on `sys.modules[…]`) are not literal constants; `exec`/`eval`, a
  non-literal `setattr` name at module level or any other `globals()`/`vars()`
  use that is not read-only leaves the module no literal constants
  (`ModuleScope.dynamic_writes`, `writes_any_global`).  The screen is static
  and not complete (a module that imports itself, `importlib`, `__dict__`
  writes through other aliases, `gc`/`ctypes`/frame tricks, mutation by
  imported modules); Engine 4's concrete cross-check (below) backs it up.

**List aliasing.**  Two list parameters of the same declared type may be one
object (`f(a, a)`).  The translator models it with `same(p, q) = (p!object ==
q!object) ∧ p == q` over fresh `Int` identity symbols; when `p += e` extends the
list in place, `q` becomes `If(same, extended, old)`.  Only the pairs that matter
are modelled, listed in parameter order as `TranslationResult.aliasing`
(`ListAliasing(first, second, condition)`).  Parameters of different list types
(`list[int]` vs `list[float]`) are assumed distinct.

Concretely executed functions (dynamic mode) produce `ExecOutcome(status="ok",
value=…)` or `status="error"`/`"timeout"`; the latter two correspond to `¬R`.

Python is the reference semantics: a symbolic proof (`VERIFIED_PROVEN`) is
cross-checked by running the implementation on sampled valid inputs, and a
violating run makes the verdict `VIOLATED` (Engine 4, §4.6, ADR 0017).

### 3.5 Determinism

All Z3 access goes through `solver.check`/`solver.check_minimized` (seeded,
time-limited).  Each query is solved in its own fresh `z3.Context` (constraints
translated in, model translated back to the caller's context), so a query does
not see the search state of earlier ones (ADR 0007).  Translation does copy one
thing: the definitions that Z3's SMT-LIB parser stored in the source context
(`define-fun` helpers and `:named` names; measured with Z3 5.5.0).  Text that can
define names is therefore parsed only in a private `z3.Context`, and its terms
are never translated out of it; comparisons happen there (ADR 0019).  Before this
rule, every `.smt2` file loaded earlier in the process gave later queries foreign
definitions, and Z3 returned other models (samples and witnesses changed, verdicts
did not).  ADR 0010 had put such in-process dependence down to Z3's own
process-wide state.  Soundness is unaffected either way, and reports are
identical across fresh processes.  Tests that pin the bounded-retry path still
run their audit in a fresh interpreter, as a precaution.  Witness minimisation
rounds are limited by a Z3 resource budget (`MINIMIZE_RLIMIT`), not by the clock,
so the kept witness does not depend on machine load (ADR 0011 §10; with a very
small `timeout_ms` the timeout backstop can still end a round first).  The sampler's
pseudo-random source is `random.Random` seeded from `random_seed` only (ADR 0014): no
imported module, earlier audit or file in the working directory changes the samples.
Mutants and samples are generated in a deterministic order.  Reports contain no
timestamps, so two runs over the same input produce identical JSON (except
`elapsed_ms` fields).

## 4. Public APIs

Signatures are binding; internal helpers are free.  All public functions have
docstrings; all code passes `mypy --strict` and `ruff check`.

### 4.0 `config.py` and `solver.py`

```python
# config.py — frozen pydantic model (extra="forbid"); defaults in parentheses
MAX_TIMEOUT_MS = MAX_SEED = 2**32 - 1          # Z3 takes both as unsigned 32-bit integers
MAX_EXEC_TIMEOUT_S = 365 * 24 * 3600.0         # one year (31,536,000 s): in effect no limit
MIN_EXEC_MEMORY_MB = 64; MAX_EXEC_MEMORY_MB = 2**43 - 1   # the largest MiB count setrlimit takes
class AuditConfig(BaseModel):
    timeout_ms: int (5000, 1..MAX_TIMEOUT_MS); random_seed: int (42, 0..MAX_SEED)
    max_mutants: int (50, >= 0); dynamic_samples: int (200, >= 1); min_mks: float (0.85, 0..1)
    exec_timeout_s: float (2.0); exec_total_timeout_s: float (120.0)
        # > 0, <= MAX_EXEC_TIMEOUT_S, finite (inf/nan: "Input should be a finite number")
    exec_memory_mb: int (2048, MIN_EXEC_MEMORY_MB..MAX_EXEC_MEMORY_MB)   # RLIMIT_AS, mapped memory
        # (linux-rlimit mode only)
    sandbox_mode: SandboxMode | None (None: the platform's strongest; ADR 0024)
    default_int_bound: int (1000, >= 1); quantifier_bound: int (8, 1..64)
    minimize_witnesses: bool (True); replay_witnesses: bool (True)
DEFAULT_CONFIG = AuditConfig()
```

```python
@dataclass(frozen=True)
class SolverOutcome: status: SolverStatus; model: z3.ModelRef | None; reason_unknown: str | None; elapsed_ms: float
def check(constraints: Sequence[z3.BoolRef], config: AuditConfig) -> SolverOutcome
def check_minimized(constraints, symbols: Sequence[z3.ExprRef], config) -> SolverOutcome
    # status = status of the first full-timeout query; minimisation only picks the model.
    # Each minimisation round: rlimit = MINIMIZE_RLIMIT (deterministic), timeout_ms as backstop.
    # Both first rewrite every constraint with without_decided_length_atoms (remembered per
    # term: an LRU of 512 entries keyed by context and AST id), then translate it into the
    # query's fresh context.
MINIMIZE_RLIMIT = 1_000_000
def without_decided_length_atoms(constraint: z3.BoolRef) -> z3.BoolRef
    # Equivalent constraint: every length bound that Length(s) >= 0 decides becomes True/False
    # (len >= c with c <= 0 and len > c with c < 0 are True; len <= c with c < 0 and
    # len < c with c <= 0 are False; also -len, abs, Not and length arithmetic, after
    # simplify(arith_lhs=True)).  Walks And/Or/Not/Implies/Xor, Bool If and quantifier bodies;
    # atoms over bound variables are kept.  Works around Z3 5.5.0's sequence solver ending
    # unknown on e.g. len(xs) >= 0 ∧ ¬(0 < len(xs) ∧ r >= xs[0]).  Unchanged term if none.
def model_value(model, term, *, config: AuditConfig | None = None) -> z3.ExprRef
    # model.eval with completion, repeated until the term stops changing (at most
    # MAX_EVAL_ROUNDS = 16 passes: one pass can leave If("" == "a", 2, 1)); closed
    # quantified sub-terms are decided with check() and the result evaluated again.
def model_values(model, symbols: Mapping[str, z3.ExprRef], *, config=None) -> dict[str, JsonValue]
def py_value(value: z3.ExprRef) -> JsonValue      # ValueError if not representable in Python
def string_val(text: str) -> z3.SeqRef            # ValueError for characters > MAX_Z3_CHAR
MAX_Z3_CHAR = 0x2FFFF; MAX_MODEL_LENGTH = 1_000_000
```

### 4.1 `ir/evaluator.py` (no z3 import)

```python
PyValue = int | float | bool | str | list[...] | None   # JSON-compatible

def evaluate(expr: Expr, env: Mapping[str, PyValue]) -> PyValue
    # Python semantics; raises EvaluationError (wrapping ZeroDivisionError, IndexError,
    # TypeError, ValueError, OverflowError, unknown name) or its subclass
    # errors.EvaluationLimitError (quantifier range/budget > MAX_QUANTIFIER_RANGE=1_000_000).
def clause_holds(clause: Clause, env: Mapping[str, PyValue]) -> bool
    # False if evaluation raises EvaluationError; re-raises EvaluationLimitError (unknown,
    # not a violation); raises ValueError for SMT-LIB clauses (expr is None).
def all_hold(clauses: Sequence[Clause], env) -> bool
def failing_clauses(clauses: Sequence[Clause], env) -> list[Clause]
```

### 4.2 `ir/z3_encoder.py`

```python
@dataclass(frozen=True)
class Encoded: value: z3.ExprRef; defined: z3.BoolRef; exact: z3.BoolRef = True
    @property holds -> z3.BoolRef        # And(defined, value) for bool exprs
    # `exact` is literally True unless quantifier_bound is set (see "Bounded mode")

def sort_of(t: TypeInfo) -> z3.SortRef
def make_symbol(name: str, t: TypeInfo) -> z3.ExprRef
def make_symbols(params: Sequence[Param], prefix: str = "") -> dict[str, z3.ExprRef]
def encode_expr(expr: Expr, env: Mapping[str, z3.ExprRef], *,
                quantifier_bound: int | None = None) -> Encoded

@dataclass
class SpecEncoding:
    spec: SpecIR
    inputs: dict[str, z3.ExprRef]          # param name -> symbol
    result: z3.ExprRef                     # the free `result` symbol
    pre: list[Encoded]                     # per precondition clause
    post: list[Encoded]                    # per postcondition clause (over `result`)
    domain: z3.BoolRef                     # D(x) from domain_bounds (True if none)
    def precondition(self) -> z3.BoolRef                 # ⋀ holds(pre) (True if empty)
    def pre_holds(self, i: int) -> z3.BoolRef
    def postcondition(self, r: z3.ExprRef | None = None) -> z3.BoolRef   # ⋀ holds(post)[result := r]
    def post_holds(self, j: int, r: z3.ExprRef | None = None) -> z3.BoolRef
    def post_defined(self, j: int, r: z3.ExprRef | None = None) -> z3.BoolRef
    def fresh_result(self, name: str) -> z3.ExprRef       # new symbol of the return sort
    def side_condition(self, r: z3.ExprRef | None = None) -> z3.BoolRef
        # ⋀ exact over all pre and post encodings, with result := r (True when unbounded)

def encode_spec(spec: SpecIR, *, prefix: str = "",
                inputs: Mapping[str, z3.ExprRef] | None = None,
                quantifier_bound: int | None = None) -> SpecEncoding
    # `inputs` lets two specs share symbols (Engine 3).  SMT-LIB clauses are parsed with
    # z3.parse_smt2_string(f"(assert {source})", decls={param: sym, "result": result}).
```

**Bounded mode** (`quantifier_bound = B`, ADR 0007).  A Python-clause quantifier
`forall/exists(i, lo, hi, body)` is encoded without Z3 quantifiers by
instantiating `body` (re-encoded with `i := lo + j`) for `j = 0 … B-1`:

| | forall | exists |
|---|---|---|
| value | `⋀ⱼ (lo+j < hi ⇒ vⱼ)` | `⋁ⱼ (lo+j < hi ∧ vⱼ)` |
| defined | `dlo ∧ dhi ∧ ⋀ⱼ (lo+j < hi ⇒ dⱼ)` | same |
| exact | `elo ∧ ehi ∧ hi - lo ≤ B ∧ ⋀ⱼ (lo+j < hi ⇒ eⱼ)` | same |

Every other node's `exact` is the conjunction of its children's `exact`
(conservative: it also covers branches that short-circuit away).  Where `exact`
holds, the bounded `value`/`defined` equal the unbounded ones, so a model of
`side_condition ∧ (bounded query)` is a model of the unbounded query (a genuine
witness).  The converse does not hold: "UNSAT within the bound" proves nothing.
SMT-LIB clauses are not expanded (`exact = True`).

**Unbounded quantifiers.**  A Python quantifier's variable is the Z3 constant
`<var>!q`, with `!` appended until no constant of the environment (or of an
enclosing binder) has that name: a Z3 `ForAll` binds every constant with the
same name and sort, and SMT-LIB symbols (unlike Python names) may contain `!`
(ADR 0011 §9).

The expansion is capped: a nest of `k` quantifiers expands each level into
`b = max(1, min(B, ⌊MAX_BOUNDED_INSTANCES^(1/k)⌋))` instances
(`MAX_BOUNDED_INSTANCES = 4096`), and the `exact` condition uses the same `b`
(`hi - lo ≤ b`), so bounded models stay genuine.  With the default `B = 8`,
nests up to depth 4 are unaffected.  A query that uses only some clauses (e.g.
"is the precondition satisfiable?") may conjoin the `exact` of exactly the
encodings it mentions instead of the full `side_condition(r)`; this is sound by
the same argument and avoids restricting inputs by postcondition ranges.

The encoder folds a non-negative integer-literal index `xs[k]` to `k` with
definedness `k < Length(xs)` (a negative literal `k`: `-Length(xs) ≤ k`), which
keeps the semantics and avoids a Z3 5.5.0 timeout on `implies(len(xs) > 0,
result == xs[0])`.  In the translator, list `x += e` extends the list object in
place (all aliases see the change, list parameters included: §3.4).

```python
FLOAT_OVERFLOW = 2**1024 - 2**970      # float(n) raises OverflowError iff |n| >= this (§3.2)

@dataclass(frozen=True)
class ListAliasing: first: str; second: str; condition: z3.BoolRef
    # two list parameters (parameter order) that the translation lets be one object;
    # `condition` is true exactly when they are (a call such as f(a, a))

@dataclass(frozen=True)
class TranslationResult:
    symbolic: bool
    reason: str | None = None
    value: z3.ExprRef | None = None
    returns: z3.BoolRef | None = None
    uses_reals: bool = False           # a float-typed expression was encoded (discarded ones
                                       # too) or a parameter/return/local type uses float
    aliasing: tuple[ListAliasing, ...] = ()

def translate_function(fn: ast.FunctionDef, params: Sequence[Param], return_type: TypeInfo,
                       inputs: Mapping[str, z3.ExprRef], *,
                       constants: Mapping[str, ConstValue] | None = None,
                       module: ModuleScope | None = None) -> TranslationResult
def module_scope_of(impl: Implementation) -> ModuleScope     # from impl.module_source
def translate_implementation(impl: Implementation, spec: SpecIR,
                             inputs: Mapping[str, z3.ExprRef]) -> TranslationResult
    # translates impl.function_ast() (module line numbers); a module that does not parse,
    # or has no module-level `def` at impl.lineno, gives symbolic=False ("line N: cannot
    # parse the source of `f`: ...")
```

Besides unsupported statements, the translation is not symbolic when another
function may run under the name, or the module may change at run time what the
body's names refer to (§3.4: later rebinding, `global` declarations, foreign
decorators, rebound builtins, dynamic code); `ir/module_scope.py` resolves these
facts, and the Python adapter uses the same resolver.

Supported statements: docstring (and other constant expression statements),
other expression statements (evaluated for their exceptions), `pass`, `x = e`,
`x = y = e`, `x: T = e`, `a, b = e1, e2` (tuple of names from tuple of
expressions; all right sides evaluated first), `x op= e`, `if/elif/else`,
`return e`, `raise …` (path ends abnormally), `assert e` (abnormal when false).
Every name the body binds is local, and so is the target of a bare annotation
`x: T` (PEP 526, reachable or not): a module constant of that name is not seen,
and a read before any assignment makes the body not symbolic ("local variable
`K` is read before any assignment to it").  A bare annotation that is reached is
not supported.
Expressions are parsed with
`parser.parse_expr_node(node, scope)` where `scope` maps parameters and
already-assigned locals to their types (a local that changes type → not
symbolic).  A local assigned on only some paths carries a "bound" condition;
reading it requires that condition (else `UnboundLocalError` → `¬returns`).  An
`int` value returned from a `float` function is promoted; any other mismatch
between value type and declared return type → not symbolic.  Branch merging:
`v = If(c, v_then, v_else)`.  Return value: an `If`-chain over the collected
`(path_condition, value)` pairs in program order.

### 4.3 `contracts.py` (no z3 import)

```python
def requires(expr: str) -> Callable[[F], F]
def ensures(expr: str) -> Callable[[F], F]
def invariant(expr: str) -> Callable[[F], F]       # postcondition with kind INVARIANT
def spec_meta(*, nondeterministic: bool = False,
              domain_bounds: dict[str, tuple[int, int]] | None = None) -> Callable[[F], F]
def get_contracts(fn: Callable[..., Any]) -> ContractMetadata   # requires/ensures/invariants/meta, source order
class ContractViolation(AssertionError)            # raised only in runtime-check mode
```

Decorators stack in any order and record clauses in *source order*.  When the
environment variable `CUSTODES_RUNTIME_CHECK=1` is set at decoration time, the
function is wrapped once (not once per decorator) and each call checks
preconditions, runs the function, then checks postconditions with
`ir.evaluator` (clauses parsed with `ir.parser` against the function's
annotations); a failed check raises `ContractViolation` naming the clause.
Otherwise the original function object is returned unchanged (zero overhead),
carrying metadata in the attribute `__custodes__`.

`ContractMetadata` is a frozen dataclass (`requires`, `ensures`, `invariants`
as tuples in source order, `nondeterministic`, `domain_bounds`, lazy `meta`
property → `SpecMeta`).  Stacked `@spec_meta` merge (`nondeterministic` OR,
bounds union; the same parameter bounded twice is an error).  Runtime mode:
env values `1/true/yes/on` enable checks; clauses and annotations are parsed on
the first call (a bad clause raises `SpecParseError` then, not at decoration);
list arguments are snapshotted so postconditions see the inputs; violation
messages use a repr that cannot raise; `EvaluationLimitError` propagates.  The
module constants a clause needs are read from the function's `__globals__` for
the names that occur *free* in it: a quantifier variable is bound in its body
only (§3.2), so a module global of the same name (e.g. the index of a
module-level `for i in range(3)`) is not looked up there.

### 4.4 Adapters

```python
# adapters/base.py
@dataclass(frozen=True)
class AdapterOptions:
    contract_libraries: frozenset[ContractLibrary] = frozenset()  # also read these (ADR 0026)
@dataclass(frozen=True)
class AdapterResult:
    units: list[FunctionUnit]                         # successfully loaded functions, source order
    errors: list[SpecParseError]                      # one per function/file that could not be loaded
    unread_contracts: Mapping[ContractLibrary, int]   # functions skipped because their only
                                                      # contracts are a library's not enabled
class SpecAdapter(Protocol):
    suffixes: tuple[str, ...]
    def __init__(self, options: AdapterOptions | None = None) -> None
    def load_source(self, source: str, *, origin: str | None = None) -> AdapterResult
    def load_path(self, path: Path) -> AdapterResult  # AdapterError if unreadable
def adapter_for(path: Path, options: AdapterOptions | None = None) -> SpecAdapter
                                                      # registry (suffix -> adapter class) in this module;
                                                      # AdapterError if no adapter handles the suffix
def load_path(path: Path, options: AdapterOptions | None = None) -> AdapterResult  # via adapter_for
def read_text(path: Path) -> str                      # UTF-8 read, AdapterError on failure
ADAPTER_REGISTRY: dict[str, str]                      # suffix -> "module:Class" (imported lazily)

# adapters/python_adapter.py
def implementation_from_source(source: str, fn_name: str, *, origin: str | None = None) -> Implementation
    # the Implementation of the (last) module-level `def fn_name`; no contract needed (the
    # benchmark pairs a reference implementation with a spec written elsewhere)
class PythonAdapter:                                  # suffixes (".py",)
    # Statically reads module-level `def`s (no import, no execution).  A function is
    # spec'd if it has a @requires/@ensures/@invariant decorator with a string-literal
    # argument, or docstring lines `requires: <expr>` / `ensures: <expr>` /
    # `invariant: <expr>` (optional leading ':' as in ':requires:').  @spec_meta keyword
    # literals are read statically.  Module-level `NAME = <int|float|bool|str literal>`
    # (also annotated) are passed as constants unless the module may rebind NAME (§3.4).
    # Each Clause gets a SourceSpan (path, line of the decorator/docstring line).
    # Malformed contracts raise SpecParseError with path and line.
    # Decorator spellings (ir/module_scope.py): a bare name the module does not bind
    # otherwise (def, class, assignment, import from elsewhere), `custodes.x` /
    # `custodes.contracts.x`, a module alias (`import custodes as cu`), a renamed import,
    # and a module-level alias (`pre = requires`) or decorator variable
    # (`increases = ensures("result > x")` used as `@increases`; also for spec_meta) whose
    # assignment is directly in the module body, has only plain Name targets and is the
    # name's only binding.  `try: from custodes import ensures` / `except ImportError:
    # <fallback>` (a `try` body that only imports existing Custodes names) counts as
    # Custodes' if nothing rebinds the name.  A name bound both to a Custodes decorator
    # and otherwise is unresolved: every function it decorates is an error ("decorator
    # `@NAME`: <why>; Custodes cannot tell whether it attaches a contract, so this
    # function is not audited.  ..."), where <why> is "`ensures` is imported from Custodes
    # at line L but also bound otherwise at line N (| bound to different Custodes
    # objects), so it may not be Custodes' when the decorator runs" for an import, and
    # "`NAME` is bound to Custodes' `ensures` at line L but also bound at line N (| bound
    # more than once | not by a plain assignment directly in the module body), so it may
    # not be that decorator when it is used" for an alias or decorator variable.
    # Names bound only to another library (icontract.ensure) are foreign decorators,
    # unless options.contract_libraries enables it (ADR 0026, adapters/library_contracts.py):
    # icontract.require/ensure and deal.pre/post/ensure lambdas become clauses, in decorator
    # order with Custodes' own; deal.has/pure/safe/example add nothing; anything else of an
    # enabled library is a per-function UNSUPPORTED_SPEC error.  A function whose only
    # contracts are a library's not enabled is counted in unread_contracts; one that also has
    # Custodes clauses is an error.  Implementation.contract_libraries records the libraries
    # read, whose decorators the symbolic translator then treats as transparent.
    # Docstring clauses: lines indented deeper than the clause line continue it, with
    # indentation measured as inspect.cleandoc does (a tab advances to the next multiple
    # of 8 columns); in a clause with continuation lines a `#` comment (found by tokenize,
    # so not one inside a string literal) ends at the end of its own line.
    # A contract is never dropped silently (ADR 0017): a method, a nested function or a
    # function defined inside a module-level if/try/with/for/while/match block that has a
    # clause decorator or docstring clauses, and a call of a clause decorator outside a
    # decorator of a module-level function (`ensures("...")(g)`), each give one error
    # (a CRITICAL UNSUPPORTED_SPEC in the report) named by qualified name: "`Account.bal`:
    # has a contract (`@ensures('result > 0')`), but contracts on methods are not audited
    # (Custodes audits module-level functions only).  ...", "`f`: has a contract (...),
    # but the function is defined inside a module-level `try` block (line N), ...",
    # "`outer.<locals>.nested`: ...", "`<module>`: line N applies Custodes' `ensures`
    # outside a decorator of a module-level function (`<snippet, <= 80 chars>`): ..."
    # (a stray call is named by its enclosing function or class, else by the name its
    # module-level statement assigns, else `<module>`; a call of an unresolved name says
    # "calls `X`, which may be a Custodes contract decorator (<why>),").
    # A contracted function the module rebinds later ("redefined or reassigned at line N;
    # only the last definition runs, so this one cannot be audited"; a `global f` below the
    # def counts as such a binding) or declares `global` in a function above it ("declared
    # `global` at line N in a function, which may rebind `f` whenever it runs; ...") is an
    # error.  A module ast.parse cannot handle gives one file-level SpecParseError; other
    # errors are per function, and the remaining functions still load.
    # Implementation.module_path is absolute for load_path.
    # Implementation.function_source is the def's text (decorators included) exactly as in
    # module_source, never dedented; Implementation.function_ast() parses module_source
    # afresh on every call and returns the module-level FunctionDef named function_name at
    # line lineno (module line numbers; SyntaxError/RecursionError/MemoryError, or ValueError
    # for null bytes, if the module does not parse; ValueError "the module has no
    # module-level `def f` at line N").
    # Cost: ModuleScope comes from one ast.walk plus the module-level statements (call
    # contexts only when a dynamic builtin is called), and the stray-contract scan runs only
    # when a cheap pre-pass finds something it could report; loading a contract-free module
    # stays within 2.5 AST visits per node (tests/test_python_adapter.py).
def load_python_source(source: str, *, origin: str | None = None,
                       fn_name: str | None = None) -> list[FunctionUnit]
    # strict convenience: raises the first SpecParseError; fn_name filters (SpecParseError if absent)

# adapters/smtlib_adapter.py
class SmtLibAdapter:                                  # suffixes (".smt2", ".smt")
def load_smtlib_source(source: str, *, origin: str | None = None) -> list[FunctionUnit]   # strict
```

SMT-LIB2 convention (one or more functions per file):

```smt2
(set-info :custodes-function "withdraw")     ; starts a new function block
(declare-const balance Int)                  ; parameters (Int|Real|Bool|String|(Seq Int)|(Seq Bool)|...)
(declare-const amount Int)
(declare-const result Int)                   ; return value (required; its sort = return type)
(assert (! (>= balance 0) :named pre_balance_nonneg))   ; names starting with pre_/requires_ → P
(assert (! (> amount 0) :named pre_amount_pos))
(assert (! (>= result 0) :named post_nonneg))           ; names starting with post_/ensures_ → Q
(set-info :custodes-domain-bounds "balance 0 1000")     ; optional
```

Unnamed assertions: precondition if they do not mention `result` (`(as result
S)` counts as a mention), else postcondition (a `pre_`/`requires_` name whose
term mentions `result` is an error).  Non-recursive `define-fun`/`define-const`
helpers are macro-expanded at the s-expression level (capture-avoiding; renamed
binders look like `i!1`; budgets `MAX_EXPANSION_STEPS = 200_000`,
`MAX_CLAUSE_LENGTH = 1_000_000`), so each `Clause.source` is a self-contained
term over the parameters and `result`; helpers before the first block marker are
shared by all blocks.  Each argument of an inlined helper is converted as Z3
converts it: an `Int` argument of a `Real` parameter becomes `(to_real arg)`, a
`Real` argument of an `Int` parameter `(to_int arg)` (the argument's sort is
Z3's own; arguments of the right sort are unchanged; Z3 rejects a body whose sort
differs from the declared result sort).  So `(define-fun twice ((a Int)) Int (* 2
a))` with a `Real` `y` makes `(= result (twice y))` the clause `(= result (* 2
(to_int y)))`.  Calls written `(|f| …)` or `((as f S) …)` are inlined like `(f
…)`, and `(as p S)` for a helper parameter, bound variable or nullary helper `p`
is substituted like `p`.

Named terms: `(! t :named f)`, at the top of an assertion or nested anywhere
(define-fun bodies and the shared prefix included), also defines `f` as an
abbreviation of `t` for the rest of that assertion and every later command, as
in SMT-LIB 2.6 and Z3; references are inlined like a nullary `define-fun`, and
an abbreviation keeps the enclosing `let` bindings `t` uses (`(let ((k …)) t)`).
A top-level name is the clause label (`pre_`/`post_` prefixes classify); a nested
name is removed from the clause text.  A name retracted by `pop`, or used before
its annotation, is unknown (Z3's "unknown constant" error at that line).

`push`/`pop` scope assertions, declarations, helpers and abbreviations as in
SMT-LIB2 (per block; `set-info` metadata is not scoped).  The stack holds one
entry per `(push n)` with its level count, so a push costs the same for every
`n`; level counts are exact (a count with more digits than Python converts:
"`(push ...)`: the level count has too many digits").  The shared prefix keeps
its scopes the same way.  An unmatched `pop` is a block error that reports the
open levels ("`(pop 6)` has no matching `push` in this block (5 scopes open)",
"1 scope open"); in the shared prefix it is "`(pop 2)` has no matching `push`
before the first `(set-info :custodes-function ...)`".
`check-sat`, `get-model`, `set-logic`, `set-option`, `exit`, `echo` and the
read-only `get-*`/`check-sat-assuming` commands are ignored; `reset`,
`declare-sort`, datatypes, `define-fun-rec`, uninterpreted functions, `match`
and unknown `:custodes-*` attributes are `SpecParseError`s.  Non-ASCII
characters in string literals are written as `\u{hex}` escapes before Z3 reads
them (characters above U+2FFFF are rejected).  `:custodes-nondeterministic
"true"` sets `SpecMeta.nondeterministic`.  A file without a block marker is one
block named after the file stem.  Each failing block reports its first error;
file-level errors come first.  Units have `implementation=None`.

Validation at load time, per block: (1) the helpers and abbreviations are
inlined with bounded work and output (the budgets above), before Z3 (whose own
expansion of nested helpers is exponential) reads them; (2) Z3 parses the block
as written (declarations, helpers and assertions on their original lines, string
literals with the same `\u{..}` escapes as the clauses), so sorts, arities and
declare-before-use are checked and errors point at the right line; (3) the
expanded clauses are encoded with `encode_spec`, as the engines will encode
them; (4) each encoded clause must be the same Z3 term as Z3's own reading of
its assertion in (2), up to bound-variable names, quantifier ids, patterns and
weights.  A divergence would be a Custodes bug and fails the block (ADR 0017):
"`<fn>`: internal error: the expanded clause `<source, cut to 80 chars>` does
not mean what Z3 reads from the assertion (inlining the helpers changed it), so
it is not analysed; please report this bug" at the assertion's line, or
"`<fn>`: internal error: Z3 reads N assertions (1 assertion) but Custodes
expanded M; please report this bug" at the block's line.  A `RecursionError`
while loading a block is "`<fn>`: the clauses are nested too deeply to analyse",
a `MemoryError` "`<fn>`: the block is too large to analyse (out of memory)"; in
the shared prefix they are "helper is nested too deeply to analyse" and "helper
is too large to analyse (out of memory)".  A shared-prefix `define-fun` that
fails leaves no abbreviations behind.

### 4.5 Runtime (sandboxed execution)

```python
# runtime/base.py
class ExecutionJob(BaseModel): module_source: str; function_name: str;
                               inputs: list[dict[str, JsonValue]]; module_path: str | None = None;
                               max_timeouts: int | None = None   # >= 1 (ADR 0011 §2)
    # module_source is already decoded (an encoding declaration in it is ignored, as by
    # compile()); module_path is where it came from (decides its import root, below)
class ExecOutcome(BaseModel):  status: Literal["ok", "error", "timeout"];
                               value: JsonValue = None; error: str | None = None
class FunctionExecutor(Protocol):
    def run(self, jobs: Sequence[ExecutionJob]) -> list[list[ExecOutcome]]

# runtime/capabilities.py (ADR 0024; imports no z3)
SandboxMode = Literal["linux-rlimit", "posix-basic", "subprocess-timeout"]   # strongest first
ProcessCleanup = Literal["process-group-and-token-scan", "process-group", "job-object", "taskkill"]
@dataclass(frozen=True)
class PlatformFeatures: platform: str; resource_limits: bool; enforced_address_space_limit: bool;
                        interval_timer: bool; process_groups: bool; token_scan: bool;
                        job_objects: bool
@dataclass(frozen=True)
class SandboxCapabilities: mode: SandboxMode; memory_limit: bool; cpu_limit: bool;
                           signal_timeouts: bool; process_groups: bool; token_scan: bool;
                           job_objects: bool
    @property process_cleanup -> ProcessCleanup
    @property warnings -> tuple[str, ...]   # fixed sentences; () for linux-rlimit
def current_features() -> PlatformFeatures
def strongest_mode(features: PlatformFeatures) -> SandboxMode
def sandbox_capabilities(requested: SandboxMode | None = None,
                         features: PlatformFeatures | None = None) -> SandboxCapabilities
    # SandboxModeError: unknown mode, or stronger than strongest_mode(features)

# runtime/sandbox.py
class SubprocessExecutor:
    def __init__(self, config: AuditConfig) -> None   # SandboxModeError (config.sandbox_mode)
    def run(self, jobs: Sequence[ExecutionJob]) -> list[list[ExecOutcome]]
    capabilities: SandboxCapabilities                 # the mode it runs in
    sandbox_used: SandboxCapabilities | None          # None until a worker ran; the job
                                                      # object can be missing in practice
        # ExecutionError if no worker can start, a job's inputs cannot be encoded, or the
        # config's exec_* limits are outside the validated ranges (only when validation was
        # bypassed, e.g. model_copy(update=...)): "cannot start the sandbox worker:
        # exec_total_timeout_s=inf is not a number of seconds above 0 and at most 3.1536e+07
        # (MAX_EXEC_TIMEOUT_S)", "... exec_memory_mb=N is not an integer from 64 to
        # 8796093022207 (MAX_EXEC_MEMORY_MB)"

# runtime/worker.py (standard library only)
TARGET_MODULE_NAME = "__custodes_target__"
def utf8_module_text(source: str) -> str       # the PEP 263 declaration rewritten to utf-8
@dataclass(frozen=True)
class ModuleLayout: import_root: str; working_directory: str; file_name: str;
                    spec_name: str = TARGET_MODULE_NAME; package: str | None = None;
                    is_package: bool = False
    @property import_directories -> tuple[str, ...]   # (import_root[, working_directory])
def module_layout(module_path: str | None, scratch: str) -> ModuleLayout
```

One worker process (`sys.executable -P -m custodes.runtime.worker`, env
`CUSTODES_RUNTIME_CHECK=0`, `PYTHONHASHSEED=0`, `PYTHONDONTWRITEBYTECODE=1`, a
random `CUSTODES_SANDBOX_TOKEN`; started in a scratch directory) runs all jobs.
For each job it loads the module (below), calls the function per input under a
per-call timeout (`alarm: "signal"`: `signal.setitimer`; `alarm: "thread"`, the
`subprocess-timeout` mode: a timer thread that calls `_thread.interrupt_main(SIGINT)`,
with a per-call ticket so a late interrupt cannot hit the next call), and serialises
results to JSON (non-JSON
return values → `status="error"`, `error="unserialisable return type …"`;
subclasses of int/float/str/list become the base type; limits: nesting depth
100, 1,000,000 list elements, 16,000,000 characters).  Module top-level code has
its own limit
`module_load_timeout(config) = min(exec_total_timeout_s, max(5, 10·exec_timeout_s))`.

**Loading a job's module** (ADR 0005, ADR 0017).  The worker writes
`module_source`, UTF-8 encoded, to a file in a per-job scratch directory (named
like the original `.py` file, else `module.py`).  A PEP 263 encoding declaration
on line 1, or on line 2 when line 1 is blank or a comment, has its encoding name
rewritten to `utf-8` (`utf8_module_text`; names that mean UTF-8, such as `utf-8`,
`UTF_8`, `utf-8-*`, are kept; the line count does not change), so the module
runs the decoded text it was given, as `compile()` would, and an original and
its `ast.unparse` mutants run the same characters.  The file is then imported
with `importlib`: `spec_from_file_location(spec_name, path,
loader=_TargetLoader("__custodes_target__", path),
submodule_search_locations=…)`, `module_from_spec`, `loader.exec_module(module)`.
`_TargetLoader` is a `SourceFileLoader` whose `path_stats` raises, so no bytecode
is read or written.  There is no `exec`/`eval` in Custodes code.  The module is
registered in `sys.modules` as `__custodes_target__` from before its code runs
until the next job (a failed load removes it at once), so `pickle`,
`typing.get_type_hints`, `inspect.getmodule` and `sys.modules[__name__]` work
during calls; `__spec__` is a `ModuleSpec`, `__loader__` and `__cached__` are
set, and `sys.argv` is left alone.  Before each load `random` is seeded as
`random.seed(0)` seeds it (through the C method `_random.Random.seed` and
`gauss_next = None`, the same state).

The import root comes from `module_layout(module_path, scratch)`.  A directory
belongs to a package if it contains `__init__.py` and its name is an identifier;
the package root is the first ancestor that does not.

* No `module_path`: the per-job scratch directory is `sys.path[0]` and the
  working directory.
* Outside a package: the module's directory is `sys.path[0]` and the working
  directory, as for `python path/to/mod.py`.
* Inside a package, the job loads as `python -m pkg.sub.mod` run from the
  package root would: `sys.path` is `[package root, the module's own directory,
  …the worker's base path]`, the enclosing package `pkg.sub` is imported first,
  `__package__ == "pkg.sub"`, `__spec__.name == "pkg.sub.mod"`, and `__name__`
  stays `__custodes_target__`.  Relative imports, absolute imports of the
  module's own package and bare sibling imports (`import rates` from
  `shop/pricing.py`) work; where both directories provide a top-level name, the
  package root wins (as with `python -m`).  `pkg/sub/__init__.py` loads as the
  package itself (`__spec__.name == __package__ == "pkg.sub"`, `__path__` its
  original directory; a relative import inside it imports the real package from
  disk, which runs that `__init__.py` a second time).  The working directory is
  the module's own directory.  Namespace packages (no `__init__.py`) are plain
  directories.

Mutants (same `module_path`) load identically.

**Isolation between jobs** (ADR 0011 §1).  Before each job the worker
unregisters the previous job's module and unloads the modules (with their
submodules) that the previous job imported from its import directories (the
import root and, inside a package, the module's own directory), so every job
imports its sibling modules and packages afresh.  A standard-library or
site-packages directory (`site.getsitepackages()`, `site.getusersitepackages()`,
`sysconfig` `stdlib`/`platstdlib`/`purelib`/`platlib`) is exempt: modules
installed there, C extensions among them, are shared like any module imported
from elsewhere.  It then resets `sys.path`, invalidates the import caches
(without importing `importlib.metadata` unless user code already did), restores
its own recursion limit and changes the working directory.  Other interpreter
state (modules imported from elsewhere, `os.environ`, changes to builtins) is
shared by the jobs of one worker.

**Standard streams.**  User code sees real `io.TextIOWrapper` streams:
`sys.stdin` reads `/dev/null` (`read()` → `""`, `input()` → `EOFError`),
`sys.stdout` and `sys.stderr` write to `/dev/null`.  They have `.buffer` and
`.fileno()`, raw names `<stdin>`/`<stdout>`/`<stderr>` and `.mode` `"r"`/`"w"`;
encoding, errors, line buffering and write-through are copied from the worker's
own standard streams (stderr's default errors `backslashreplace`; under `-u`
stdout and stderr have a raw `FileIO` buffer).  The streams are fresh for every
job, installed again before every load and call (so stdin is reset per call) and
not closed at job end.  fd 1 stays `/dev/null`; the protocol writes to a private
duplicate of the original fd 1.

**Isolation from user code** (ADR 0017).  What the worker does between user
calls (decoding inputs, serialising results, writing protocol lines, the time
limits with `setitimer` and handlers set through `_signal.signal`, the
faulthandler watchdog, the user streams and the recursion limit) uses only C
functions bound when the worker module is imported and the worker's own code,
which resolves builtins in a private snapshot `dict(vars(builtins))` installed as
the module's `__builtins__`.  Protocol lines come from one `_json.make_encoder`
C encoder built at import (compact separators, ASCII, `NaN`/`Infinity` allowed).
So user code that patches `json.dumps`, `JSONEncoder` methods, `time.monotonic`,
`signal.setitimer`/`signal.signal`, `os.makedirs`, `os.chdir`, `os.path.join`,
`random.seed`, `importlib.invalidate_caches` or `sys.setrecursionlimit`, or that
rebinds `builtins.int`/`len`/`isinstance`/`str`/…, cannot corrupt the protocol
or a result.  Limit: in later jobs of the same worker, Python's own import
machinery still sees builtins a previous job rebound (shared interpreter state).

**Recursion limit.**  A limit that user code sets applies to that job's user
code (the module load and every later call of the job:
`sys.getrecursionlimit()` returns it).  While the worker decodes, serialises and
reports, it restores its own start-up limit if the user's is lower.  Each job
starts from the worker's own limit.

Protocol (version 1, one JSON object per stdout line on a private copy of fd 1;
fd 1 itself points at `/dev/null`): `ready` (after setup, before user code),
then per job `loaded` and one `call` line per input, then the job's result line.
Ints over 2000 bits travel as `{"$int": hex}`, dict inputs as `{"$dict": …}`.

Failures are charged precisely (ADR 0010):

* a crash during a call → that input gets `status="error"` (`worker crashed: …`);
  a stall (the faulthandler watchdog, armed at 1.25× and kept below 1.5× of the
  phase allowance, ends a call stuck in C code) → `status="timeout"` with
  `… could not be interrupted (the worker stalled)`; the inputs after it resume
  in a new worker;
* a crash or stall while loading the module → `import failed: …` for every input;
* inputs not run to completion because the worker's wall clock
  `exec_total_timeout_s` ran out, or because the worker died
  `MAX_WORKER_DEATHS_PER_JOB = 3` times on earlier inputs, get
  `status="error"` with an error starting with `NOT_RUN_PREFIX = "not run: "`
  (`runtime.base.is_not_run(outcome)`).  Engines treat these as neither
  violation nor evidence (Engine 2: neither killed nor survived);
* a job that was the first job of a worker that died is not run again; other
  jobs without a result are retried alone before anything is charged to them;
* a job with `max_timeouts = M` stops calling after `M` per-call timeouts (counted
  across resumed workers via the protocol keys `max_timeouts`/`timeouts`); its
  remaining inputs are `not run: N earlier calls of this job exceeded the per-call
  time limit (max_timeouts=M)`.

Limits (the request, protocol version 2, carries `memory_mb` and `cpu_s`, each `null`
when the sandbox mode has no such limit, ADR 0024): `RLIMIT_AS = exec_memory_mb`
(`linux-rlimit` only; address space, not resident memory: the
bare worker already maps ≈ 250 MB under a locale from glibc's locale archive, such as
`en_US.UTF-8`, and ≈ 35 MB under `LANG=C`), `RLIMIT_CPU` = wall clock + 30 s,
`RLIMIT_CORE = 0`.  Inside the worker, a limit too large for `setrlimit`
(`OverflowError`) is skipped as no limit, and a watchdog allowance beyond the
platform's timer range leaves the parent's wall clock as the bound.  On Linux the
parent waits for a worker by polling a pidfd (`poll()` in slices of at most
86,400 s), elsewhere with `Popen.wait(timeout)`.  After a worker ends, the parent
SIGKILLs its process group and this user's processes whose environment carries
the worker's token (Linux, best effort; an unprivileged parent, uid ≠ 0 with no
effective capabilities, skips other users' `/proc` entries by owner).

### 4.6 Engines

```python
# engines/search.py — shared witness search (ADR 0007)
@dataclass(frozen=True)
class SearchOutcome: status: SolverStatus; model: z3.ModelRef | None; bounded: bool;
                     reason_unknown: str | None; elapsed_ms: float
QueryBuilder = Callable[[int | None], tuple[list[z3.BoolRef], list[z3.ExprRef]]]
    # bound -> (constraints, symbols to minimise).  For bound B the builder encodes every
    # spec with quantifier_bound=B and MUST include each encoding's side_condition(r)
    # for every result term it uses.
def search(build: QueryBuilder, config: AuditConfig, *, minimize: bool = True) -> SearchOutcome
    # 1. build(None) -> check_minimized/check.  SAT/UNSAT -> returned (bounded=False).
    # 2. UNKNOWN -> build(config.quantifier_bound); if the bounded constraints are identical
    #    to the unbounded ones (no Python quantifier), return UNKNOWN.  Bounded SAT ->
    #    SAT with bounded=True (genuine witness).  Bounded UNSAT/UNKNOWN -> UNKNOWN with
    #    reason "<unbounded reason>; no witness with quantifier ranges <= B".
    # UNSAT is only ever returned from the unbounded query.
    # An engine may build later queries in bounded mode only, once one of its searches
    # needed the bounded retry (sampling does); an UNSAT from such a query is never a proof.
# engines/vacuity.py — Engine 1
def audit_vacuity(spec: SpecIR, config: AuditConfig) -> VacuityReport
    # CheckOutcome names: CHECK_VACUOUS_PRECONDITION, CHECK_UNSATISFIABLE_SPEC,
    # CHECK_TAUTOLOGICAL_POSTCONDITION (= reporting.models.HARD_GATE_CHECKS),
    # redundancy_check_name(kind, i), CHECK_UNDERSPECIFIED_OUTPUT, partial_check_name(kind, i).
    # Helper queries (minimisation, guard/equivalence refinements) are not recorded and never
    # produce SOLVER_UNKNOWN.  Witnesses are replayed with the evaluator; a mismatch adds a
    # WITNESS_REPLAY_MISMATCH WARNING.  FLOAT_ABSTRACTION / STRING_ABSTRACTION INFOs come first.
# engines/sampling.py
def sample_inputs(spec: SpecIR, config: AuditConfig, *, count: int | None = None,
                  impl_ast: ast.FunctionDef | None = None) -> list[dict[str, JsonValue]]
    # boundary values (<= count/4) -> Z3 boundary atoms (lhs-rhs in {0, 1, -1}, from the
    # preconditions and impl_ast branch tests) -> Z3 enumeration (blocking clauses,
    # per-parameter novelty, widest-gap rounds for floats) -> seeded pseudo-random values
    # (random.Random(f"custodes-sampling-random-source:{random_seed}"), ADR 0014; ints: range
    # ends, small offsets, log-uniform bit sizes, fixed-width limits ±2**k±1, uniform; floats:
    # specials down to 5e-324, log-uniform binary exponents, overflow-safe uniform; a value is
    # repeated across same-typed parameters with p = 0.15; ADR 0016 §5) -> Z3 top-up.  Every
    # input satisfies D and all_hold(P).  SMT-LIB preconditions:
    # Z3 sources only.  str/list specs are not minimised.  MAX_SAMPLED_LENGTH = 8.
# engines/mutants.py
@dataclass(frozen=True)
class GeneratedMutant: mutant_id: str; operator: MutationOperator; description: str; line: int | None;
                       tree: ast.FunctionDef; source: str; diff: str
@dataclass(frozen=True)
class MutantSet: mutants: list[GeneratedMutant]; total_candidates: int; original_source: str
def generate_mutants(fn: ast.FunctionDef, return_type: TypeInfo, *, max_mutants: int = 50) -> MutantSet
    # GeneratedMutant also carries original/mutated snippets (MutantResult.original/mutated).
    # Never mutated: the function's own defaults, annotations, decorators and docstring,
    # nested-function annotations/decorators, match patterns.  Nested-function defaults are
    # mutated (they run in the body).  RETURN mutants only for the function's own returns.
def mutant_module_source(module_source: str, function_name: str, mutant: GeneratedMutant) -> str
    # replaces the body of the last module-level `def function_name` (ast.unparse output)
def mutant_rebinding_source(module_source: str, function_name: str, mutant: GeneratedMutant) -> str
    # the module unchanged + a second `def function_name` with the mutant's body (used only
    # when the in-place mutant module fails to load, e.g. a module-level self-check)
# engines/mutation.py — Engine 2 (exact rules: the module docstring; ADR 0011 §2-§5)
def audit_mutations(unit: FunctionUnit, config: AuditConfig, executor: FunctionExecutor, *,
                    implementation_violated: bool = False) -> MutationReport
    # implementation_violated: Engine 4 said VIOLATED (api.audit_unit passes it).  The
    # classification and the MKS do not change; WEAK_SPEC then says a survivor may be the
    # correct behaviour ("... But `f` itself violates its contract (see IMPL_VIOLATION), so a
    # survivor may be the correct behaviour: fix the implementation first and audit again,
    # then strengthen the postconditions ..."), and its details gain implementation_violated.
    # WEAK_SPEC states the score with reporting.models.score_texts (0.846 against 0.85).
    # Symbolic: QUERY_EQUIVALENCE (D ∧ P ∧ Distinct: UNSAT -> EQUIVALENT) and QUERY_SURVIVAL
    # (D ∧ P ∧ M.returns ∧ (¬F.returns ∨ F ≠ M) ∧ Q(M): SAT -> SURVIVED, UNSAT -> KILLED), both
    # through search(); unknown / untranslatable mutants run dynamically (SYMBOLIC_FALLBACK INFO:
    # details.samples = inputs that actually ran, details.not_run_samples = the rest; "none ran
    # (why)" when nothing could run, ADR 0016 §6).
    # Dynamic: one sandbox batch (original + mutants + survivor replays + Python cross-checks of
    # Real-abstracted EQUIVALENT/KILLED verdicts); mutant jobs carry max_timeouts =
    # MUTANT_MAX_TIMEOUTS = 3; load-failed mutant/replay jobs run again rebound in a second batch
    # (still failing -> UNKNOWN).  Samples skipped: not run for either program, or the original
    # timed out.  int/float results compare as Python numbers (bool included).
    # SURVIVED > KILLED > UNKNOWN (no comparable sample, or only inconclusive ones) >
    # UNDECIDED_OR_EQUIVALENT.  MutantResult.reason: why dynamic / why undecided.
    # MKS = killed / (killed + survived); mks_lower_bound adds unknown to the denominator.
    # A unit without an implementation: mode DYNAMIC, fallback_reason "no implementation".
    # A survivor whose outputs cannot be read from Z3's model keeps its inputs (note "the
    # outputs could not be read from Z3's model (...); the input could", plus ", and the
    # outputs shown are those of the concrete replay" when the replay ran).
# engines/equivalence.py — Engine 3 (B's parameters are mapped onto A's symbols by position)
def check_equivalence(a: SpecIR, b: SpecIR, config: AuditConfig) -> EquivalenceReport
    # QUERY_PRECONDITION: D ∧ (P_a ⊕ P_b), bounded mode conjoining only the preconditions'
    # exactness (ADR 0010 §4); QUERY_POSTCONDITION: D ∧ P_a ∧ P_b ∧ (Q_a(r) ⊕ Q_b(r)) with
    # side_condition(r) of both; both always run.  QUERY_SHARED_DOMAIN: is D = D_a ∧ D_b
    # satisfiable?  EQUIVALENT iff both disagreement queries UNSAT and D satisfiable; disjoint
    # domain_bounds -> UNKNOWN + PRECONDITION_DISAGREEMENT WARNING without witness (ADR 0011 §6).
    # Every UNKNOWN query adds a SOLVER_UNKNOWN WARNING.  Witnesses are minimised and, for
    # Python clauses, replayed with the evaluator (WITNESS_REPLAY_MISMATCH on a mismatch).
    # Finding.function: the shared name, else "<a> vs <b>".
def check_implication(a: SpecIR, b: SpecIR, config: AuditConfig) -> SolverStatus
    # UNSAT of P_a ∧ P_b ∧ D ∧ Q_a ∧ ¬Q_b  ⇒ "Q_a implies Q_b on the shared domain";
    # UNKNOWN (never UNSAT) when no input satisfies D ∧ P_a ∧ P_b.
def cluster_specs(specs: Sequence[SpecIR], config: AuditConfig = DEFAULT_CONFIG) -> ClusteringReport
    # Greedy: a spec joins the first cluster it is EQUIVALENT to (compared with the first
    # member when all specs share positional domain_bounds, else with every member: equivalence
    # is not transitive across different bounds, ADR 0011 §7).  UNKNOWN counts as "not
    # equivalent" and the pair is listed in unknown_pairs.  One DisambiguationQuestion per pair
    # of clusters (postcondition conflict preferred) from the comparison that separated them;
    # none for unknown pairs or pairs without a readable witness.  Prompt formats:
    # "When x=1, should result=2 be allowed?"; inputs joined "a=1 and b=2" / "a=1, b=2 and c=3";
    # no parameters: "When called with no arguments, ...".
# engines/verifier.py — Engine 4
def verify_implementation(unit: FunctionUnit, config: AuditConfig,
                          executor: FunctionExecutor) -> VerificationReport
    # Query 1 (D ∧ P ∧ ¬R) conjoins only the preconditions' exactness in bounded mode;
    # query 2 conjoins side_condition(r).  Dynamic mode counts a wrong-typed return value as
    # ¬R, drops not-run samples (VerificationReport.samples_not_run) and treats samples whose
    # postconditions cannot be evaluated as inconclusive (samples_inconclusive).
CROSS_CHECK_SAMPLES = 50     # in __all__
    # Both queries UNSAT -> the proof is cross-checked by execution (ADR 0017): the
    # implementation runs on sample_inputs(spec, config, count=min(config.dynamic_samples,
    # CROSS_CHECK_SAMPLES), impl_ast=...) with the dynamic mode's judgement (failing
    # postcondition, raise, timeout or wrong return type = violation).
    # A violation: VIOLATED, mode DYNAMIC, with
    #   PROOF_CONTRADICTED (WARNING) "Z3 proved that `f` satisfies its contract, but running
    #   the implementation in Python contradicts the proof on the valid input x=… (see the
    #   IMPL_VIOLATION finding): <cause>. Python is the reference semantics, so the verdict is
    #   VIOLATED."; cause, first that applies: a timeout, the float -> Real abstraction
    #   (ADR 0004), a counterexample character above U+2FFFF (ADR 0008), else "no `float` or
    #   `str` abstraction explains the difference, so Custodes' symbolic model of `f` does
    #   not match what Python runs ..."; details {symbolic_verdict: "verified_proven",
    #   verdict: "violated", abstraction: "float -> Real" | "str -> Z3 String (characters
    #   <= U+2FFFF)" | null, samples, violating_samples, counterexample};
    #   the usual IMPL_VIOLATION, ending " Found by running the implementation on N sampled
    #   valid inputs to cross-check Z3's proof (see PROOF_CONTRADICTED): K violate the
    #   contract; this is the smallest." (1 violates; no "smallest" for one),
    #   details.symbolic_verdict = "verified_proven";
    #   fallback_reason "Z3 proved the contract, but running the implementation on sampled
    #   valid inputs to cross-check the proof contradicts it", plus " (the <abstraction>
    #   abstraction)" when the cause is one.
    # No violation: VERIFIED_PROVEN, mode SYMBOLIC, VerificationReport.cross_check_samples =
    # the conclusive samples (0 for every other verdict).  No conclusive sample (the module
    # does not load, no valid input, ...): VERIFIED_PROVEN with PROOF_UNCHECKED (INFO) "Z3's
    # proof that `f` satisfies its contract could not be cross-checked by running the
    # implementation: <why>. The verdict rests on the symbolic proof alone.", details
    # {reason, samples, not_run_samples, inconclusive_samples}.  Cost: one more worker start
    # (about 0.2 s) plus sampling per proven function.
    # FLOAT_ABSTRACTION is also reported when only discarded expressions of the body are
    # float (TranslationResult.uses_reals).  A symbolic counterexample whose list parameters
    # are one object (TranslationResult.aliasing true in the model) is not replayed (the
    # sandbox passes every input as a separate value): the input is described "xs=[0],
    # ys=[0] (with `xs` and `ys` the same list object)" and details.aliased_parameters =
    # [["xs", "ys"]].  An int input of magnitude >= FLOAT_OVERFLOW in a counterexample adds
    # " The input `x` is beyond the range of `float` (magnitude at least 2**1024 - 2**970):
    # Python raises OverflowError converting it to `float`. If such inputs are not meant to
    # be valid, bound it with a precondition (for example `abs(x) <= 10**15`) or
    # `@spec_meta(domain_bounds=...)`." ("The inputs `a`, `b` are ... them") and
    # details.beyond_float_range.  A result that cannot be read from Z3's model is noted
    # ("the result could not be read from Z3's model (...)", "; the result shown is that of
    # the concrete replay") with details.witness_error; Engines 1 and 3 likewise keep the
    # inputs of a witness whose outputs cannot be read.
```

### 4.7 Application layer (`api.py`) and benchmark (`bench/`)

```python
# api.py — the only place that composes engines; CLI, MCP server and bench call it.
def audit_unit(unit: FunctionUnit, config: AuditConfig, executor: FunctionExecutor) -> FunctionAudit
    # vacuity → verifier (NOT_APPLICABLE without an implementation) → mutation (if
    # implementation and no CRITICAL vacuity finding; implementation_violated = the verifier
    # said VIOLATED);
    # FunctionAudit.findings = all engine findings in that order.
def audit_paths(paths: Sequence[Path], *, config: AuditConfig = DEFAULT_CONFIG,
                fn_name: str | None = None, executor: FunctionExecutor | None = None,
                changed: ChangedFiles | None = None) -> AuditReport
    # changed (ADR 0025): only changed files are read; AuditReport.changes = ChangeReport(
    # base, merge_base, audited, skipped, no_targets); a missing path is still an error
    # files and directories (recursive, sorted, only suffixes with an adapter; hidden dirs,
    # __pycache__ and symlinked dirs are skipped); a load error becomes a CRITICAL
    # UNSUPPORTED_SPEC Finding in AuditReport.errors ("path:line: message", ADR 0013 §2) and
    # the functions that loaded are still audited; min_mks = config.min_mks.
    # AuditReport.files lists every file an adapter read, also those without fn_name; a
    # missing, unreadable or non-regular file, or one no adapter handles, is not read and is
    # only in errors (with its path).  So `audit x.py --fn nope` reports "0 functions audited
    # in 1 file", a missing path "0 functions audited in 0 files".
def audit_source(source: str, *, language: Literal["python", "smtlib"] = "python",
                 origin: str | None = None, fn_name: str | None = None,
                 config: AuditConfig = DEFAULT_CONFIG,
                 executor: FunctionExecutor | None = None) -> AuditReport
def diff_sources(source_a: str, source_b: str, *, fn_name: str | None = None,
                 language_a/b: Literal["python", "smtlib"] = "python", origin_a/b: str | None = None,
                 config: AuditConfig = DEFAULT_CONFIG) -> EquivalenceReport
    # fn_name None → each source must contain exactly one spec'd function (CustodesError otherwise)
def diff_paths(path_a: Path, path_b: Path, *, fn_name: str | None = None,
               config: AuditConfig = DEFAULT_CONFIG) -> EquivalenceReport
def verify_source(source: str, *, fn_name: str | None = None, origin: str | None = None,
                  config: AuditConfig = DEFAULT_CONFIG,
                  executor: FunctionExecutor | None = None) -> list[VerificationReport]
def score_sources(candidate_source: str, gold_source: str, fn_name: str, *,
                  config: AuditConfig = DEFAULT_CONFIG,
                  executor: FunctionExecutor | None = None) -> RewardBreakdown
    # reference implementation = the gold source's `fn_name` def (candidate's if gold has none)
def disambiguate(requirement: str, signature: str, *, generator: SpecGenerator, samples: int,
                 config: AuditConfig = DEFAULT_CONFIG) -> DisambiguationReport
    # generate → merge repeated clauses (distinct_clauses) and reject oversized candidates
    # (> MAX_CANDIDATE_CLAUSES=32 clauses or MAX_CANDIDATE_CHARS=8000 chars: UNSUPPORTED_SPEC)
    # → build SpecIR per candidate (SPEC_PARSE_ERROR) → Engine 1 filter (hard-gate findings
    # reject; GeneratedSpec.error → GENERATION_ERROR) → Engine 3 cluster_specs on the valid ones.
```

`executor=None` means "construct `SubprocessExecutor(config)`" (api.py is a composition
root).  `DisambiguationReport(requirement, signature, model, candidates: list[CandidateSpec],
clustering: ClusteringReport | None)` and `CandidateSpec(index, requires, ensures, valid,
rejection_reason)` live in `reporting/models.py`.

```python
# bench/schema.py — frozen pydantic models (extra="forbid")
SpecSource(requires: list[str], ensures: list[str]); ParamSpec(name, type: str)
Signature(name, params: list[ParamSpec], return_type: str)   # .to_params(), .text()
Domain = fintech | access_control | scheduling | algorithms | data_validation
TrapKind = vacuous | tautological | weak | inequivalent
Trap(trap_id, kind, description, spec: SpecSource)
BenchTask(task_id, domain, requirement_nl, signature, reference_impl: str, gold_spec, traps: 2-3)
    # task_id / trap_id: non-empty single lines of printable text (str.isprintable for every
    # character), e.g. "task_id: Value error, must be a single line of printable text: found
    # the non-printable character U+001B at position 1" (the character is never echoed);
    # the result models (TaskResult, TrapResult, ModelTaskResult) are not validated this way
    # .gold_ir(), .trap_ir(trap) -> SpecIR (parser.build_spec)
RewardBreakdown(validity_gate_passed, gate_failure, impl_consistency, mks (Engine 2's raw MKS),
                mks_component (the adjusted term, <= 0.3), pre_equivalent, post_credit,
                post_relation: equivalent|candidate_implies_gold|gold_implies_candidate|none|unknown,
                total_reward, notes)
TrapResult(trap_id, kind, reward, caught, failure_modes, surviving_mutants)
TaskResult(task_id, domain, gold, traps, error, elapsed_s, gold_failure_modes,
           gold_surviving_mutants)
MutantExample(mutant_id, line, original, mutated, witness: Witness | None)
    # at most MAX_MUTANT_EXAMPLES = 3 per spec or suite, the first in Engine 2's order
SourceFile(path, source)   # path: relative, "/"-separated, `.py`, Python-name parts; source parses
TestSuiteTask(kind="tests", task_id, domain, description, target: list[SourceFile] (one module,
              or modules of one package directory), tests: list[SourceFile] (test_*.py or
              *_test.py), planted: sorted subset of PLANTABLE_MODES)   # .target_path
TestSuiteResult(task_id, domain, planted, found, caught, passed, mks, surviving_mutants, error,
                elapsed_s)
    # caught: planted ⊆ found when something was planted, else the audit passed
SuiteReport(suite, evaluate_traps, tasks, test_suites, domain_mean_reward, gold_pass_rate,
            trap_catch_rate, traps_total, traps_caught, wall_time_s)
    # .failure_reasons, .passed (something ran and nothing failed), .test_suites_caught

# bench/reward.py — the normative rules are its module docstring (ADR 0009, 0011 §5, 0012)
def compute_rlvr_reward(candidate: SpecIR, gold: SpecIR, impl_source: str, *,
                        config: AuditConfig | None = None,
                        executor: FunctionExecutor | None = None) -> RewardBreakdown
    # gate (SIGNATURE_MISMATCH | VACUOUS_PRECONDITION | UNSATISFIABLE_SPEC |
    # TAUTOLOGICAL_POSTCONDITION | UNDECIDED_GATE_CHECK: <checks> | UNSUPPORTED_SPEC) -> 0.0;
    # else 0.20·impl + 0.30·MKS term + 0.20·pre + post (0.30 | 0.15 | 0), Fraction arithmetic.
    # Effective preconditions (differing domain_bounds become clauses); excluded-input query
    # D_g ∧ P_g ∧ ¬(D_c ∧ P_c) ∧ ¬Q_g(r); MKS term = killed/(killed+survived+unknown) after
    # rule 3a-c; Python cross-check with float or reference timeouts.  Invariant: >= 0.85
    # only if effective preconditions AND postconditions are proved equivalent to the gold's.
    # Float tasks whose postconditions earned credit for a relation: after the sampled
    # cross-check, a dispute search on up to MAX_DISPUTE_INPUTS = 8 inputs both specs accept
    # (those on which they judge the reference's output differently first; Python clauses
    # only, none for SMT-LIB).  Every sub-expression of each postcondition that mentions
    # neither `result` nor a quantifier variable is evaluated in Python on the input, and Z3
    # (seeded, time-limited, through engines.search) solves the residual conditions for an
    # output one spec allows and the other forbids; it counts only if the Python evaluator
    # confirms it on the clauses as written.  It can only withdraw credit.  Notes: "on the
    # input {sample} the candidate allows the output {v}, which the gold spec forbids (an
    # output Z3 found for both specs' postconditions with everything that does not depend
    # on `result` evaluated in Python on that input)", or "... the candidate forbids the
    # output {v}, which the gold spec allows ...".  When Engine 4 finds the reference VIOLATED on a float task and the sampled
    # cross-check also found a violation, the consistency note adds "; in Python the
    # reference implementation violates the candidate on a sampled input too: ...".
def score_spec(candidate, gold, impl_source, *, config=None, executor=None) -> ScoredSpec
    # ScoredSpec(reward: RewardBreakdown, surviving_mutants: tuple[MutantExample, ...],
    #            failure_modes: tuple[str, ...]); compute_rlvr_reward returns its .reward
def surviving_examples(report: MutationReport) -> tuple[MutantExample, ...]
def effective_spec(spec: SpecIR) -> SpecIR; def signature_problem(candidate, gold) -> str | None
def reference_implementation(impl_source: str, gold: SpecIR) -> Implementation
WEIGHT_IMPL, WEIGHT_MKS, WEIGHT_PRE, WEIGHT_POST, WEIGHT_POST_PARTIAL (Fractions)

# bench/failure_modes.py (no Z3)
MODE_DESCRIPTIONS: dict[str, str]   # report order: REPORTED_MODES first, then the others
REPORTED_MODES = (VACUOUS_PRECONDITION, TAUTOLOGICAL_POSTCONDITION, WEAK_SPEC,
                  TAUTOLOGICAL_ASSERTION, NO_ASSERTIONS, OVER_MOCKED_TEST, UNKNOWN)
def spec_failure_modes(reward, *, min_mks, verification=None, mutation=None) -> tuple[str, ...]
    # the gate failure (UNKNOWN for an undecided gate check), else IMPL_VIOLATION, WEAK_SPEC,
    # PRECONDITION_/POSTCONDITION_DISAGREEMENT, and UNKNOWN for each undecided question
def suite_failure_modes(report: AuditTestsReport) -> tuple[str, ...]
    # every finding kind (SOLVER_UNKNOWN -> UNKNOWN), plus UNKNOWN when unknown mutants could
    # bring a kill score below min_mks

# bench/runner.py
TRAP_REWARD_THRESHOLD = 0.85
Corpus(tasks: tuple[BenchTask, ...], test_tasks: tuple[TestSuiteTask, ...])
def load_corpus(name: str = "starter") -> Corpus             # both kinds of record
def load_suite(name: str = "starter") -> list[BenchTask]     # datasets/<name>.jsonl or <name>_25.jsonl
def parse_corpus(text: str, *, origin: str = "<suite>") -> Corpus
    # "kind": "spec" (the default) or "tests"; any other kind, and a task_id used twice
    # across both kinds, is a SpecParseError
def parse_suite(text: str, *, origin: str = "<suite>") -> list[BenchTask]   # the spec tasks
    # records split at "\n" only (a trailing "\r" is ignored; U+2028, U+0085, \v, \f inside
    # strings do not split); every malformed line, oversized integers included, is a
    # SpecParseError "<path>:<line>: invalid JSON: ..." / "invalid benchmark task: ...";
    # a record nested more than MAX_RECORD_NESTING = 64 deep (brackets outside strings,
    # counted before decoding) is "invalid JSON: the record is nested too deeply to read"
    # on every Python version (3.14's json reads deeper records than 3.11-3.13's)
def trap_caught(kind: TrapKind, total_reward: float) -> bool  # gated kinds: == 0.0; others: < 0.85
def evaluate_task(task, config=None, executor=None, *, evaluate_traps=True) -> TaskResult
def evaluate_test_task(task: TestSuiteTask, config=None) -> TestSuiteResult
    # writes the target at the root and the tests under tests/ of a temporary project, then
    # api.audit_tests(tests, target=..., project_root=root); needs pytest
def run_tasks(tasks, *, evaluate_traps, config=None, jobs=None, suite="custom",
              test_tasks=()) -> SuiteReport   # test-suite tasks run one after another, last
    # jobs > 1: a "spawn" ProcessPoolExecutor, max_tasks_per_child=1 (each task in a fresh
    # interpreter, ADR 0010); callers need an `if __name__ == "__main__":` guard
def run_suite(name="starter", *, evaluate_traps, config=None, jobs=None) -> SuiteReport
def score_candidates(task, candidate_specs: Sequence[SpecSource], *, config=None,
                     executor=None) -> list[RewardBreakdown]   # unparsable -> SPEC_PARSE_ERROR
def score_model(generator: SpecGenerator, suite: str, tasks: Sequence[BenchTask], *,
                samples: int, config=None, jobs=None) -> ModelBenchReport
    # `bench --model`: generate `samples` candidates per task (in this process), score them
    # (jobs > 1: in fresh worker processes); a task whose generation raises
    # LLMUnavailableError gets ModelTaskResult.error and mean 0.0, the others still run.
# bench/schema.py (model benchmark)
ModelTaskResult(task_id, domain, candidates: list[CandidateResult], mean_reward, error, elapsed_s)
ModelBenchReport(suite, model, samples, tasks, mean_reward, domain_mean_reward, wall_time_s)
    # .failed_tasks: tasks with error set (the CLI then exits 2 after printing, ADR 0013 §1)
```

`SuiteReport.passed`: at least one task ran, every gold spec scores exactly 1.0, (with traps)
every trap is caught, and every test-suite task is judged as planted; `failure_reasons` names
each failing task, trap and test suite.

```python
# reporting/markdown.py — `custodes bench --report-md PATH` (ADR 0027)
MAX_LISTED_EXAMPLES = 10   # surviving mutants in the report, picked round-robin across specs
Provenance(command, generated, fixed_time, custodes, python, z3, pytest, platform, seed,
           timeout_ms, max_mutants, min_mks, sandbox, model, samples)
def generated_at(environ=None) -> tuple[str, bool]
    # SOURCE_DATE_EPOCH (digits only, else BenchReportError) or now; "%Y-%m-%dT%H:%M:%SZ"
def collect_provenance(config, *, command, sandbox, model=None, samples=None,
                       environ=None) -> Provenance
def render_bench_markdown(report: SuiteReport | ModelBenchReport, provenance) -> str
    # sections: Result, Failure modes (REPORTED_MODES always, then the others found), Results
    # by task, Surviving mutants (diff fences longer than any backtick run inside), and
    # Reproducibility.  No timings: the same inputs and versions give the same bytes.
```

### 4.8 Interfaces

```python
# reporting/terminal.py — all CLI output goes through these (rich; no print elsewhere)
def render_audit(report: AuditReport, console: Console) -> None
def render_equivalence(report: EquivalenceReport, console: Console) -> None
def render_disambiguation(report: DisambiguationReport, console: Console) -> None
def render_suite(report: SuiteReport, console: Console) -> None
def render_model_bench(report: ModelBenchReport, console: Console) -> None
    # render_audit: a VERIFIED_PROVEN verdict shows "cross-checked: running it on N sampled
    # valid inputs agrees with the proof" or "cross-checked: no, the implementation could not
    # be run (see PROOF_UNCHECKED)"; under "Surviving mutants" of a VIOLATED implementation it
    # prints SURVIVORS_OF_A_VIOLATED_IMPLEMENTATION; MKS headline and lower bound use
    # score_texts.  render_suite: a header "task  domain  gold", a muted legend "one line per
    # trap: caught or missed, kind, reward, trap id", a rule, then per task a line "task_id
    # domain gold" and one line per trap indented by TRAP_INDENT = 4: "caught|MISSED <kind
    # padded> <reward:.4f> <trap_id>" ("-" for a task without traps).  Every trap line of the
    # starter suite fits 80 columns.
def escape_controls(text: str) -> str
    # C0 controls except TAB and LF (so CR, VT, FF, ESC), DEL, C1 U+0080-U+009F and the bidi
    # controls U+061C, U+200E, U+200F, U+202A-U+202E, U+2066-U+2069 written as \xNN (code
    # point <= 0xFF) or \uNNNN.  The CLI consoles (stdout_console, stderr_console,
    # plain_text) apply it to every text segment they print, keeping colours and styles;
    # json_text writes the same characters as \uXXXX JSON escapes (json.loads returns the
    # original data).
# CLI stream helpers (cli.py writes nothing itself; a test checks this, ADR 0015 §10):
#   stdout_console, stderr_console, tolerate_unencodable, json_text, print_json, print_version,
#   print_error, print_warning, print_traceback, plain_text, render_audit_summary
# reporting/models.py additions: Witness.not_returned: dict[str, Literal["raises","timeout"]]
#   (Engine 2 sets it for a reference/mutant call that raised or timed out) and
#   Witness.output_text(label); value_repr/int_too_long for values too long to print.
    # witness/result values go through reporting.models.value_repr (an int too long for
    # Python to print is shown as "<int with N decimal digits>", ADR 0013 §4) and are cut to
    # MAX_VALUE_CHARS for display.
#   score_texts(score, threshold) -> (score_text, threshold_text): the threshold with two
#   decimals when exact, else repr (0.504); the score with two decimals, more when needed so
#   that the printed numbers compare as the real ones do (11/13 against 0.85 -> "0.846").
#   Used by WEAK_SPEC, AuditReport.failure_reasons ("`f`: mutation kill score 0.846 is below
#   the minimum 0.85"; "`f`: 1 mutant could not be classified; the mutation kill score (S)
#   could be as low as L if it survives, below the minimum M; an undecided mutant is not a
#   pass") and the terminal.  agree(count, singular, plural) and counted(count, singular,
#   plural=None) ("1 mutant", "2 sampled inputs were") give messages their number agreement.
# reporting/sarif.py
def to_sarif(report: AuditReport, *, base_path: Path | None = None) -> dict[str, JsonValue]
    # SARIF 2.1.0: one run, tool.driver {name "Custodes", version, informationUri (only when
    # the installed package declares a home page: information_uri()/home_page(), ADR 0013 §9),
    # rules: exactly one per FindingKind, 25 in all, for both commands (id = kind value,
    # shortDescription, help, tags ["custodes", "specification"], or ["custodes", "testing"]
    # for TEST_AUDIT_KINDS;
    # defaultConfiguration.level from the kind's typical severity: PROOF_CONTRADICTED
    # "warning", PROOF_UNCHECKED "note"); load errors are results under UNSUPPORTED_SPEC,
    # their kind (ADR 0015 §8)},
    # one result per finding: ruleId, level (critical→error, high→error, warning→warning,
    # info→note); for an AuditTestsReport: load errors, static findings, mutation findings,
    # then suppressed findings with "suppressions": [{"kind": "inSource"}];
    # report.sandbox (if code ran) → run.properties.custodes.sandbox, and one
    # invocations[0].toolExecutionNotifications {level "warning"} per sandbox warning (ADR 0024);
    # message.text (+ witness), locations[physicalLocation.artifactLocation.uri relative to
    # base_path with uriBaseId "%SRCROOT%", region.startLine ≥ 1], partialFingerprints.
    # Validates against tests/fixtures/sarif/sarif-schema-2.1.0.json.
# llm/generator.py — optional; anthropic/openai imported lazily inside providers only
class GeneratedSpec(BaseModel): requires: list[str]; ensures: list[str]; raw: str; error: str | None
class SpecGenerator(Protocol):
    model: str
    def generate(self, requirement: str, signature: str, n: int) -> list[GeneratedSpec]
    # n independent requests (at most max_concurrency in flight); a refusal, truncation or
    # unparsable output is a GeneratedSpec with error set; API failures raise
    # LLMUnavailableError.  Sampling is not deterministic (ADR 0013 §10).
def generator_for(model: str, *, api_key: str | None = None) -> SpecGenerator
    # PROVIDERS table by model-name prefix: claude → AnthropicGenerator; gpt, o1, o3, o4 →
    # OpenAIGenerator (a model matches a prefix it equals or starts with "<prefix>-");
    # LLMUnavailableError without package or credentials.
    # Anthropic: DEFAULT_MODEL "claude-opus-5-5", output_config.format (JSON schema) + effort
    # "high" (omitted for models that reject it), no sampling parameters; fallbacks="default"
    # with beta server-side-fallback-2026-07-01 only for SERVER_SIDE_FALLBACK_PREFIXES.
    # OpenAI: Responses API, strict JSON-schema output, store=False.
# cli.py — Typer app `custodes` (audit | audit-tests | diff | disambiguate | bench | mcp), SPECS.md
#   §8.1; audit-tests: ADR 0022 and §4.9 below.
#   Top-level --help: "... Exit codes: 0 passed; 1 the gate failed (diff: the specs are not
#   proved equivalent); 2 usage, load or internal error.  See each command's --help."
#   Exit codes (ADR 0013 §1): 0 = passed, 1 = the gate failed (AuditReport.passed False,
#   diff not proved equivalent, disambiguate candidates disagree or none valid, bench gate
#   failed), 2 = usage, load, LLM-unavailable or internal error (audit: nothing loaded;
#   bench --model: some task could not be scored, after printing the report).
#   audit --output picks the format from the suffix (.sarif/.json) unless --format is given;
#   --timeout-ms 1..2**32-1, --seed 0..2**32-1 (config.MAX_TIMEOUT_MS/MAX_SEED),
#   --max-mutants >= 1.  JSON output = the report's fields + "passed" + "failure_reasons";
#   strict output streams are switched to backslashreplace, surrogateescape streams to a handler
#   that writes escaped file-name bytes raw and backslash-escapes the rest (ADR 0013 §5, ADR
#   0016 §7).  A closed stdout pipe raises errors.OutputClosedError -> `error:` line, exit 2
#   (terminal.StdoutWatch covers Click/Rich's own broken-pipe exit for --help); with no stdout
#   (sys.stdout is None) nothing is written.  When stderr's reader is gone too (e.g.
#   `custodes audit ... 2>&1 | head -1`), the stderr console drops the line, points fd 2 at
#   the null device and the exit code stays 2; stdout is pointed there as well, so Python's
#   final flushes succeed.
#   audit --output FILE prints a one-line summary counting AuditReport.files ("... 0
#   functions in 0 files; ..." for a file no adapter handles).
#   AuditReport.failure_reasons (one sentence each, ADR 0009) says why the gate failed: a
#   CRITICAL finding, a hard-gate Engine 1 check that ended UNKNOWN, an implementation that
#   is not verified (NOT_APPLICABLE exempt), MKS < min_mks, or UNKNOWN mutants that could
#   bring it below (mks_lower_bound < min_mks, ADR 0011 §5).  render_audit prints them, and
#   the JSON/MCP output includes them.
#   `audit` reports a path that does not exist, or that cannot be stat'ed or read (EACCES,
#   ENAMETOOLONG: "cannot read `p`: <strerror>"), as a CRITICAL UNSUPPORTED_SPEC finding (exit 1
#   if anything else loaded, else 2); `diff` rejects a missing file as a usage error (ADR 0015 §8,
#   ADR 0016 §7).

# mcp_server.py — stdio MCP server (SPECS.md §8.2; ADR 0006, ADR 0015).  Imports no LLM SDK.
def build_server(config: AuditConfig = DEFAULT_CONFIG) -> MCPServer   # mcp 2.x; FastMCP on 1.x
def main(config: AuditConfig = DEFAULT_CONFIG) -> None                # `custodes mcp`
# Tools (async; engine work in a worker thread from a dedicated anyio.CapacityLimiter(1), under
# one module-level lock, one call at a time; queued calls wait in the event loop, ADR 0016 §3):
#   audit_python_spec(source_code: str, fn_name: str | None = None, min_mks: float = 0.85,
#                     libraries: list["deal" | "icontract"] | None = None)
#   (the contract tools audit source text, so they have no incremental mode)
#       -> AuditResult(passed, failure_reasons, next_steps, min_mks, version,
#                      functions: list[FunctionSummary], load_errors: list[Finding],
#                      sandbox: SandboxReport | None)
#       next_steps: load errors, CRITICAL findings, undecided checks, the implementation's
#       counterexample, <= MAX_LISTED_MUTANTS survivors, unclassified mutants, then
#       UNDERSPECIFIED_OUTPUT / PARTIAL_CLAUSE warnings; stop when passed and next_steps == [].
#       With a VIOLATED implementation a survivor's step ends "The implementation violates
#       the contract, so this mutant may be the correct behaviour: fix the implementation
#       first, then audit again before strengthening the postconditions", and the overflow
#       step says "audit again after fixing the implementation".
#   diff_python_specs(source_a: str, source_b: str, fn_name: str) -> DiffResult
#   verify_python_impl(source_code: str, fn_name: str | None = None) -> VerifyResult
#       VerificationSummary / VerificationResult carry cross_check_samples (int, default 0).
#   score_spec_rlvr(candidate_source: str, gold_source: str, fn_name: str) -> RewardBreakdown
#   audit_tests(tests: list[str] (min 1, non-empty), target: str | None = None,
#               min_mks: float = 0.85, project_root: str | None = None,
#               python: str | None = None, max_mutants: int = 50, changed_only: bool = False,
#               base: str | None = None) -> AuditTestsResult   (mcp_test_audit.py)
#       paths relative to project_root (else the server's cwd) are made absolute for
#       api.audit_tests; with project_root, every string of the result has the root prefix
#       stripped; `python` with a "/" is a path under project_root, else looked up on PATH.
#       AuditTestsResult(passed, failure_reasons (the report's), next_steps, min_mks, version,
#       tests_found, files, findings: list[AuditTestsFinding(finding_kind, severity, file,
#       line, test, reason (first sentence), fix, witness, mutant_diff)], suppressed,
#       functions: list[TargetFunctionSummary(... surviving_mutants, unknown_mutants <= 5)],
#       mutation, changes, sandbox).  next_steps: unreadable files, gate findings (CRITICAL
#       first), untested functions, survivors (<= 5 each, then a count), undecided mutants that
#       could hide a low score, warnings.  Tool errors: nothing readable, changed_only + base,
#       ChangeSetError, ExecutionError.
# Arguments: extra="forbid", strings verbatim (no JSON pre-parsing), min_mks a strict number in
# [0, 1].  Errors → isError tool results naming the argument (`source_code:7: …`); an
# unparsable candidate in score_spec_rlvr scores 0.0 (SPEC_PARSE_ERROR).  Results:
# model_dump(mode="json") + JSON safety (non-finite → null, long ints → "<int with N decimal
# digits>", lone surrogates escaped).  Cancellation (notifications/cancelled, EOF):
# cancellation.CancellationToken interrupts Z3, kills the sandbox worker and stops clause
# evaluation; no response is sent for a cancelled call.  A failed call's exception frames are
# cleared and gc runs while the lock is held (its Z3 terms are freed before the next call
# builds its own); the ToolError is raised unchained after the release (ADR 0016 §2).  stdio:
# unreadable requests get -32700/-32600 with their id (null when it cannot be read; a request
# id that is neither a string nor an integer gets -32600, integral floats echoed as ints);
# stdout carries only the protocol.

# cancellation.py
class CancellationToken: cancelled: bool; cancel(); raise_if_cancelled(); interrupter(fn) (ctx)
def cancellation_scope(token) -> ContextManager[CancellationToken]; def current_token() -> CancellationToken | None
def check_cancelled() -> None        # raises errors.OperationCancelled (a BaseException)
# solver._run interrupts the query's Z3 context every INTERRUPT_REPEAT_S = 5 ms from a joined
# daemon thread until check() returns (Z3 drops an interrupt that arrives before check()
# installs its handler); ir.evaluator.evaluate checks the token on entry and every
# CANCEL_CHECK_INTERVAL = 4096 quantifier indices; SubprocessExecutor kills its worker and
# starts none once cancelled; api checks the token before each engine, each function and once
# more before a use case returns: a cancelled operation never returns a result (ADR 0016 §1).
```

### 4.9 `custodes audit-tests` (`testaudit/`, ADR 0022)

```python
# api.py
def audit_tests(paths: Sequence[str | Path], *, target: str | Path | None = None,
                mutation: bool = True, config: AuditConfig = DEFAULT_CONFIG,
                max_mutants: int | None = None,   # None: config.max_mutants
                fail_on: Severity = DEFAULT_FAIL_ON,   # HIGH
                python: str | None = None, jobs: int = 1, test_timeout_s: float = 300.0,
                memory_mb: int = 4096, project_root: str | Path | None = None,
                runner: SuiteRunner | None = None,
                changed: ChangedFiles | None = None) -> AuditTestsReport
    # min_mks = config.min_mks; Hypothesis seed = config.random_seed; checks cancellation
    # before returning.  changed (ADR 0025): static checks on changed test files only
    # (unchanged ones are parsed for the mapping), mutation of changed target files only
    # (unchanged ones become resolution_only); no changed target → skipped_reason.

# testaudit/suite.py
@dataclass(frozen=True) class SuiteAuditRequest: paths; target=None; mutation=True;
    config=AuditConfig(); options=MutationOptions(); fail_on=HIGH; project_root=None;
    changed: ChangedFiles | None = None
def project_root(paths) -> Path      # nearest directory with pyproject.toml, setup.cfg,
                                     # setup.py, pytest.ini or tox.ini; else the cwd
def audit_test_suite(request, runner_factory: Callable[[], SuiteRunner] | None)
    -> AuditTestsReport
    # files: discovery.python_files (test_*.py, *_test.py; hidden/__pycache__/site-packages/
    # node_modules/venv dirs skipped), sorted; unreadable/unparsable → CRITICAL
    # UNSUPPORTED_SPEC load error (function "<file>").  runner_factory is called only when
    # mutation testing runs.

# testaudit/checks.py
def audit_test_file(path: str, source: str, config: AuditConfig) -> FileAudit
    # FileAudit(parsed, tests, findings, suppressed); SyntaxError for a file that does not
    # parse.  Checks: NO_ASSERTIONS (CRITICAL), TAUTOLOGICAL_ASSERTION (CRITICAL; WARNING in a
    # test whose name or docstring mentions NaN or equality), BROAD_EXCEPTION_SWALLOW,
    # OVER_MOCKED_TEST (HIGH "proven" / WARNING "heuristic"), TRIVIAL_HYPOTHESIS_ASSUME (HIGH).
    # A Z3 query that ends UNKNOWN is a SOLVER_UNKNOWN finding (UNDECIDED_TEST_CHECK_KIND),
    # never "no finding".  SUPPRESSION_PATTERN: "# custodes: ignore[KIND, ...]" on the
    # finding's line, a decorator line, the def line(s) or a comment line before the body.

# testaudit/logic.py — tiers: ALL_VALUES ("all values": every Python value) and NUMBERS
# ("numbers": ints and floats other than NaN).
def always_true(expression, config, *, known=None, shadowed=frozenset()) -> Decision
def contradictory(expressions, config, *, known=None, shadowed=frozenset()) -> Decision
    # Decision("proved", tier) | "not_proved" | "undecided" (a query that could have proved
    # it ended UNKNOWN).  known: Hypothesis-strategy bounds; shadowed: rebound builtins.
# Only pure expressions (no calls except len/isinstance/bool, no attribute access with side
# effects) are translated; anything else is "not proved", so no finding is invented.

# testaudit/mapping.py
def read_targets(target: Path, *, test_paths, test_directories, project_root=None)
    -> Targets
    # Targets(modules, by_name, resolvable, problems, ambiguous); .targets (without the
    # resolution-only __init__.py files read above a single-file or subpackage target),
    # .at(path).  Excluded from a directory target: test files, conftest.py, files under a
    # test path strictly inside the target dir, files in tests/ or test/ dirs below it (a
    # single target file is always read).  TargetModule.names: package name, then longer
    # names through each directory up to, not including, the project root (realpaths);
    # .name = relative to the target until map_tests renames it to the name the tests use;
    # .longest resolves relative imports.  Not used for mapping (notes in `ambiguous`): a
    # name two files claim; a name whose first part is in sys.stdlib_module_names; a name
    # whose first part a sys.path directory of the tests (pytest's basedir, the first dir
    # upward without __init__.py, of each test directory and of each conftest.py between it
    # and the project root) defines as a different file.  `resolvable` (every name one
    # module claims) follows re-exports between targets.  Methods are keyed `name`,
    # `name.setter`, `name.deleter` (TargetFunction.role).
def map_tests(test_files, targets, *, project_root, read_conftest) -> SuiteMapping
    # SuiteMapping(mapped: list[MappedFunction(function, test_files)], unmapped: list[str]).
    # Explicit imports only: from-imports, `import m` + `m.f`, classes (__init__; methods the
    # file or its conftest.py files read as attributes; property setters/deleters where such
    # an attribute is stored/deleted), star imports (a name the enclosing scope binds is not
    # one), re-exports (also `from .x import *`) up to MAX_REEXPORT_DEPTH = 5, conftest.py
    # imports above a test file.  ImportTable.of(tree, package=package_of(path)) resolves
    # relative imports; ImportTable.resolve_all gives every import of a name.  Granularity:
    # the test file.

# testaudit/mutation.py
@dataclass(frozen=True) class MutationOptions: min_mks=0.85; max_mutants=50;
    test_timeout_s=300.0; mutant_timeout_floor_s=10.0
def run_mutation_testing(mapped, targets, runner, *, project_root, options, display)
    -> MutationResult(functions: list[TargetFunctionMutation], not_mutated: list[str])
    # Per distinct test-file set, one baseline run on the original code: it must pass and
    # import the function's file, else the functions are not tested (gate fails).  Mutants:
    # engines.mutants.generate_mutants (return family only for int/float/bool annotations;
    # async functions not mutated), spliced with spliced_module_source(..., line=def line).
    # Mutant timeout = min(test_timeout_s, max(floor, 3 × baseline + 5)).  passed + file
    # imported → SURVIVED; failed (a test failed, no collection error) + file imported →
    # KILLED (killed_by = first failing node id); timeout, error, no_tests, or a run that
    # never imported the mutated file → UNKNOWN with a reason, never KILLED.  After all
    # mutants, a control run of each baseline: if it no longer passes, the tests are not
    # repeatable and the function is not tested.
    # MKS = killed / (killed + survived); mks_lower_bound adds unknown to the denominator.
    # MKS < min_mks → HIGH WEAK_TEST_SUITE at the function (details: mks, survived).
    # A served file the run imported through a loader it could not replace
    # (outcome.unserved) → UNKNOWN.  MutationOptions rejects min_mks outside [0, 1] or NaN,
    # max_mutants < 1, time limits that are not positive and finite.

# runtime/base.py
SuiteStatus = Literal["passed", "failed", "no_tests", "timeout", "error"]
class ServedModule(BaseModel): path: str; source: str | None = None   # a watched file
class SuiteRunJob(BaseModel):  test_files: list[str] (min 1); cwd: str;
                               served: list[ServedModule]; timeout_s: float (> 0)
class SuiteRunOutcome(BaseModel): status; exit_code: int | None; failed: list[str];
                               passed: int; skipped: int;
                               imported: list[str]   # paths of served files imported
                               unserved: dict[str, str]   # path → loader class it kept
                               detail: str | None; duration_s: float
class SuiteRunner(Protocol):
    python: str
    def run(self, jobs: Sequence[SuiteRunJob]) -> list[SuiteRunOutcome]   # job order

# runtime/pytest_runner.py
class PytestRunner:   # implements SuiteRunner
    def __init__(self, *, python=None, jobs=1, memory_mb=4096, hypothesis_seed=0,
                 sandbox_mode: SandboxMode | None = None) -> None   # SandboxModeError
    def run(self, jobs) -> list[SuiteRunOutcome]
    capabilities: SandboxCapabilities; sandbox_used: SandboxCapabilities | None
    # ExecutionError when the interpreter cannot start; OperationCancelled when cancelled;
    # KeyboardInterrupt / a cancelled outer token cancels the batch's own token, which kills
    # the running processes and drops the queued jobs (the caller waits in 0.2 s slices so
    # a signal handed to a worker thread is seen).  A relative `python` with a separator is
    # made absolute; a bare name is looked up on PATH.
    # Each job: a fresh `python <bootstrap> <job file>` process in its own session (not
    # `-I`: the project's sys.path and site-packages apply; the bootstrap is copied to a
    # temporary directory), env = parent's + PYTHONHASHSEED=0,
    # PYTHONDONTWRITEBYTECODE=1, a per-run HYPOTHESIS_STORAGE_DIRECTORY, TMPDIR/TEMP/TMP and
    # RUN_TOKEN_ENV; --basetemp, report/log/debug outputs and the pytest cache in the run's
    # directory; on POSIX the read end of a pipe (pass_fds) whose EOF tells the run that
    # Custodes died (on Windows the job object ends the run with Custodes); rlimits AS =
    # memory_mb (linux-rlimit), CPU = (timeout + 30 s) × cpu_count (not in
    # subprocess-timeout); killed at the timeout by runtime.processes.ContainedProcess
    # (process group and, in linux-rlimit, the token scan; job object or taskkill on Windows).  pytest exit 0 → passed, 1 → failed, 5 →
    # no_tests, else error; any collection error → error; a pytest-timeout failure →
    # timeout.  cli.main turns SIGTERM into the same unwinding as Ctrl-C (exit 143).

# runtime/pytest_bootstrap.py (standard library and pytest only; never imports custodes)
#   ServingFinder (first on sys.meta_path, kept first by FrontPinned when pytest inserts
#   its assertion rewriter at 0): for a name whose last part is a served file's stem, asks
#   the finders after it (re-entrancy guarded) where the name resolves; only if the spec's
#   origin is a served file (realpath) does it record the import and, for a mutant, swap
#   in mutant_loader(spec): MutantLoader (a SourceFileLoader: __file__ = the original path,
#   the mutant's text encoded as its coding cookie says, its bytecode never read or
#   written, linecache filled with the mutant, other files such as package data read as
#   usual) for a plain loader or pytest's rewriter, a subclass of (MutantLoader, the
#   loader's class) for another SourceFileLoader subclass, else the original spec and an
#   `unserved` entry.  Nothing else is touched.  pytest arguments: -x -q -p no:randomly
#   --basetemp=<run dir>, then the test files.  run_control's hookwrappers (pytest-cov's
#   early namespace; pytest_cmdline_parse, trylast) set on the parsed config, for the
#   plugins loaded: --junitxml/log_file/--html/--json-report-file/--report-log/--debug into
#   the run's directory, pastebin off, xdist single-process, no_cov, hypothesis_seed, and
#   cache_dir through config._inicache (a UsageError when that is not a dict).  Writes a JSON
#   result (exit_code, failed, passed, skipped, imported, unserved, timed_out,
#   collection_errors) and exits with pytest's status.
```

## 5. Data flow (`custodes audit file.py`)

```
cli.audit → api.audit_paths → adapters.base.load_path(file) → AdapterResult(units, errors)
   for each unit:  vacuity.audit_vacuity(spec)
                   verifier.verify_implementation(unit)        (NOT_APPLICABLE without implementation; proofs cross-checked by execution)
                   mutation.audit_mutations(unit, implementation_violated=…)
                                                               (if implementation and no CRITICAL vacuity finding)
   → FunctionAudit(findings = all engine findings) → AuditReport
   → reporting.terminal | JSON (model_dump_json) | reporting.sarif → exit code (AuditReport.passed)
```

`custodes audit-tests tests --target src`:

```
cli.audit_tests → api.audit_tests → testaudit.suite.audit_test_suite(request, PytestRunner)
   for each test file:  checks.audit_test_file → findings, suppressed
   with --target:       mapping.read_targets(src) + mapping.map_tests(test files)
                        mutation.run_mutation_testing(mapped, runner):
                            baseline run per test-file set → mutants → runner.run(jobs)
   → AuditTestsReport (failure_reasons / passed, fail_on)
   → reporting.terminal.render_test_audit | JSON | reporting.sarif → exit code
```

## 6. Extension points

* **New spec language**: implement `SpecAdapter` in `adapters/<lang>_adapter.py`
  and register it in `adapters/base.py`'s registry.  Nothing else changes.
* **New mutation operator**: add a `MutationOperator` member and a generator
  function to the operator table in `engines/mutants.py`.
* **New finding kind**: add a `FindingKind` member; SARIF rules are generated
  from the enum, so the exporter needs no change.  For a test-audit kind, also add it to
  `TEST_AUDIT_KINDS` (SARIF tag `testing`, terminal severity order).
* **New static test check**: add a method that yields findings to `_TestChecker` in
  `testaudit/checks.py` and call it in `_TestChecker.run` (suppression and the gate apply
  automatically).
* **Another test runner** (e.g. a remote one): implement `runtime.base.SuiteRunner` and pass
  it to `api.audit_tests(runner=...)`.
* **New LLM provider**: add a provider class to `llm/generator.py`'s provider table.
* **New benchmark suite**: drop a `<suite>.jsonl` into `bench/datasets/`.

## 7. Distribution and integrations (ADR 0018)

These sit outside `src/custodes`. They only call the CLI or the MCP server, so they add no code
path to the engines.

| Path | Responsibility (one sentence) |
|---|---|
| `pyproject.toml` | Package metadata for PyPI (`custodes`, `Apache-2.0`, ADR 0023); the version is read from `custodes.__version__`, and the README's relative links are made absolute for PyPI at build time. |
| `action.yml` | The reusable composite GitHub Action: installs Custodes with `uv tool install`, runs `custodes audit --format sarif`, uploads the report, fails on the gate. |
| `.github/workflows/ci.yml` | Lint, `mypy --strict`, the suite on Python 3.11 to 3.15 (coverage at least 85% on 3.11), a build and wheel smoke test, and a run of `action.yml`. |
| `.github/workflows/release.yml` | On a `v*` tag: check the version metadata, build, publish to PyPI with trusted publishing, create the GitHub release. |
| `.github/workflows/custodes-example.yml` | The same audit as `action.yml`, spelled out as plain steps (the SPECS.md section 8.3 example). |
| `.claude-plugin/marketplace.json` | The Claude Code marketplace `custodes`, which lists the plugin below. |
| `plugins/custodes/` | The Claude Code plugin: `.mcp.json` starts `uvx --from custodes==<version> custodes mcp`; `skills/audit-specs/` tells the model when and how to audit specs. |

`tests/test_packaging.py` keeps the version, the citation, the plugin, its MCP pin and the
CHANGELOG consistent. `tests/test_github_action.py` runs the action's audit step.

* **New release**: follow "Releasing" in `CONTRIBUTING.md`. `tests/test_packaging.py` names any
  place that was missed.
* **New MCP tool**: add it to `mcp_server.TOOL_NAMES` and to the tool table of
  `plugins/custodes/skills/audit-specs/SKILL.md`. A test compares the two.
