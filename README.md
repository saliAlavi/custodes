# Custodes

[![CI](https://github.com/saliAlavi/custodes/actions/workflows/ci.yml/badge.svg)](https://github.com/saliAlavi/custodes/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](pyproject.toml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

**Custodes checks that your tests, and your specifications, can catch bugs.**

A test suite can be green and still check nothing. A test may have no assertion, or an
assertion that is always true, or an `except Exception: pass` that hides the failure, or check
only its own mocks. AI coding agents write such tests often, because they make the suite pass.
Formal specifications have the same problem: a contract can "verify" because it says nothing.

Custodes finds these problems and shows the evidence. Some it finds by reading the code, with
the Z3 solver where a proof is needed. For the rest it runs your tests against small deliberate
bugs in your code (*mutants*). Each mutant that every test still passes is a concrete bug your
tests would let through, and Custodes shows it as a diff.

```bash
pip install git+https://github.com/saliAlavi/custodes   # not on PyPI yet: see Install
custodes audit-tests tests --target src                  # can my tests catch bugs?
custodes audit my_module.py                              # does my contract say anything?
```

**Who it is for**

- **Python developers.** Find out whether green tests mean anything before you rely on them,
  and check every pull request in CI (`--changed-only`, `--base`, the
  [GitHub Action](#github-action-and-sarif)).
- **Anyone reviewing code that an AI agent wrote.** Custodes finds the tests that cannot
  fail. With the [Claude Code plugin](#claude-code-mcp-server-and-plugin), the agent checks
  its own tests and fixes them.
- **Teams that write contracts.** This covers Custodes' `@requires`/`@ensures`,
  [icontract or deal](#already-using-icontract-or-deal), and SMT-LIB2. Custodes finds
  contracts that are vacuous, tautological or too weak. It proves two versions equivalent, or
  shows an input on which they differ.
- **Researchers who train models to write specs.** Custodes gives a verifiable
  [reward](#rlvr-reward) that empty specs cannot game, and a [benchmark](#benchmark) whose
  report comes out the same every run.

*Quis custodiet ipsos custodes?* Who guards the guards? Tests and specifications guard your
code, and Custodes checks the guards.

Every verdict comes from a real Z3 query or a real run of the code; nothing is mocked or
hard-coded. A check that Custodes cannot decide is reported as `UNKNOWN`, and `UNKNOWN` never
passes. Custodes works offline, needs no API key, and gives the same answer every time.

You can use it as:
- a CLI, with SARIF output for code scanning;
- a [GitHub Action](#github-action-and-sarif);
- an [MCP server and Claude Code plugin](#claude-code-mcp-server-and-plugin) for coding agents;
- a [Python library](#python-api).

This README is the short overview and reference. The [manual](docs/MANUAL.md) is the place to
start. It explains why Custodes exists and walks through each feature with a small example you
can run. It also has a chapter on using Custodes with AI coding agents such as Claude Code
([chapter 6](docs/MANUAL.md#6-custodes-with-ai-coding-agents)). The
[reference](docs/REFERENCE.md) has every option, status, finding kind, rule and limit in full.

## Contents

- [What it catches](#what-it-catches)
- [Install](#install)
- [Quickstart](#quickstart)
- [Writing contracts](#writing-contracts)
- [SMT-LIB2 specs](#smt-lib2-specs)
- [CLI reference](#cli-reference)
- [The four engines](#the-four-engines)
- [GitHub Action and SARIF](#github-action-and-sarif)
- [Claude Code (MCP server and plugin)](#claude-code-mcp-server-and-plugin)
- [RLVR reward](#rlvr-reward)
- [Benchmark](#benchmark)
- [Python API](#python-api)
- [Security](#security)
- [Determinism](#determinism)
- [Development](#development)
- [Contributing](#contributing)
- [Citation](#citation)
- [License](#license)

## What it catches

| Problem | For example | How Custodes shows it |
|---|---|---|
| **A test that cannot fail** | no assertion; `assert len(x) >= 0`; `except Exception: pass`; a test that checks only its own mocks | Static checks, proved with Z3 where it matters: `NO_ASSERTIONS`, `TAUTOLOGICAL_ASSERTION`, `BROAD_EXCEPTION_SWALLOW`, `OVER_MOCKED_TEST`, `TRIVIAL_HYPOTHESIS_ASSUME`. |
| **Tests too loose to catch bugs** | `assert apply_discount(1000, 10) <= 1000` passes for most wrong discounts | Mutation testing runs your tests against small bugs in your code, and shows each bug they let through as a diff (`WEAK_TEST_SUITE`). |
| **A spec that says nothing** | preconditions that no input meets; `result == result` | Engine 1 proves it with Z3 and reports `VACUOUS_PRECONDITION`, `UNSATISFIABLE_SPEC` or `TAUTOLOGICAL_POSTCONDITION` (CRITICAL). |
| **A weak spec** | it verifies, but it also accepts obviously wrong implementations | Engine 2 mutates the implementation and finds the mutants the spec still accepts, each with a concrete input (`WEAK_SPEC`). Engine 1 adds `UNDERSPECIFIED_OUTPUT` when one input allows several results. |
| **Intent drift** | two specs for the same requirement disagree on edge cases | Engine 3 proves the specs equivalent, or finds an input (and output) where they disagree. `disambiguate` turns each disagreement into a yes/no question. |

Engine 4 checks an implementation against its own spec, with a proof where it can.

## Install

You need Python 3.11 or later, on Linux, macOS or Windows. The full test suite runs on Linux with
Python 3.11 to 3.15; CI also runs the portable tests and the commands on macOS and Windows.

The checks that only read code (`audit` of contracts and SMT-LIB2 files, `diff`, and `audit-tests`
without `--target`) work the same everywhere. Code that Custodes runs (implementations and mutants
in `audit`, your tests in `audit-tests --target`) is isolated as well as the platform allows:

| Platform | Sandbox mode | Memory limit | CPU-time limit | Per-call time-out | Processes the code starts |
|---|---|---|---|---|---|
| Linux | `linux-rlimit` | yes | yes | interrupts the call | ended, also those that left the process group |
| macOS, other POSIX | `posix-basic` | no | yes | interrupts the call | ended if they stay in the process group |
| Windows | `subprocess-timeout` | no | no | interrupts Python code; a blocked call ends the worker | ended with the run's job object |

The wall-clock limits apply everywhere. A report that ran code has a `sandbox` section that names
the mode and lists what it does not protect against, and the terminal shows those warnings outside
Linux. `--sandbox-mode` picks a weaker mode; a stronger one than the platform has is an error
([ADR 0024](docs/adr/0024-sandbox-modes-per-platform.md)).

**Custodes is not on PyPI yet.** Until its first release is published, install it from
GitHub:

```bash
pip install git+https://github.com/saliAlavi/custodes
uv tool install git+https://github.com/saliAlavi/custodes   # or this, with uv
custodes --version                                          # custodes 0.1.0
```

Once it is on PyPI, `pip install custodes` will work, and the commands below, in the manual
and in the reference are written for that.

**From PyPI** (once published):

```bash
pip install custodes              # or: uv tool install custodes, or: pipx install custodes
custodes --version                # custodes 0.1.0
pip install 'custodes[llm]'       # optional: adds the [llm] extra
uvx custodes audit my_module.py   # or run it once without installing (uv)
```

The `[llm]` extra (`anthropic>=2.20.0`, `openai>=3.66.0`) is needed only by `custodes
disambiguate` and `custodes bench --model`. Everything else works without it and without
network access: `audit`, `diff`, `bench`, the MCP server and the Python API.

**From source**, to run the examples below or to work on Custodes:

```bash
git clone https://github.com/saliAlavi/custodes.git
cd custodes
uv sync                     # .venv with Custodes, Z3 and the dev tools (pytest, mypy, ruff)
uv run custodes --version   # custodes 0.1.0
uv sync --extra llm         # optional: also install the [llm] extra
```

With pip instead of [uv](https://docs.astral.sh/uv/), run `pip install -e .` (or
`pip install -e '.[llm]'`) inside a virtual environment.

The examples below run in the checkout with `uv run`. With an installed `custodes` command, leave
the `uv run` prefix out.

## Quickstart

All commands run from the root of the checkout, which has the `examples/` and `docs/examples/` files. The outputs are
real, cut where marked `...`: a line `...` stands for lines left out, and a line that ends in
`...` is cut there, together with the rest of its finding.

### 1. Check that tests can fail

An AI agent wrote three tests for `apply_discount`
([`test_pricing.py`](docs/examples/test_audit/1_agent_tests/test_pricing.py)). pytest passes
them all. Custodes reads them without running them:

```console
$ custodes audit-tests docs/examples/test_audit/1_agent_tests/test_pricing.py
Custodes 0.1.0 audit-tests: 3 tests in 1 file

Findings (2 critical, 1 high, 0 warning, 0 info)
    CRITICAL (2)
        CRITICAL  NO_ASSERTIONS  in `test_pricing.py::test_discount_runs`
            `test_discount_runs` has no assertion, so it passes whatever the code under test
            returns. Assert on the result (`assert result == expected`), or use `pytest.raises` for
            an error you expect.
            location: docs/examples/test_audit/1_agent_tests/test_pricing.py:4
...
    HIGH (1)
        HIGH  BROAD_EXCEPTION_SWALLOW  in `test_pricing.py::test_a_bad_percent_is_handled`
            `except Exception:` with a body that only passes hides every error raised in the `try`
            block, including a TypeError from a typo or a wrong argument, so the test passes
            whatever happens. Let errors propagate, or catch only the exception you expect and
            assert on it.
...
Verdict: FAILED
...
```

Two of the three tests check nothing. The exit code is 1, so CI fails.

### 2. Find the bugs your tests let through

In [`2_real_asserts`](docs/examples/test_audit/2_real_asserts/test_pricing.py) the first two
tests now assert on real results. `--target` adds mutation testing. Custodes changes
`apply_discount` in 23 small ways, one at a time, and runs the tests against each change. Your
files are never modified.

```console
$ custodes audit-tests docs/examples/test_audit/2_real_asserts/test_pricing.py --target docs/examples/test_audit/2_real_asserts/pricing.py
...
        HIGH  WEAK_TEST_SUITE  in `pricing.apply_discount`
            The tests in `docs/examples/test_audit/2_real_asserts/test_pricing.py` still pass after
            6 changes to `pricing.apply_discount` (line 3: `percent < 0` -> `percent <= 0`; line 3:
            `percent < 0` -> `percent < 1`; line 3: `percent < 0` -> `percent < -1`; and 3 more):
            they kill 17 of 23 mutants, a score of 0.74 (minimum 0.85). Add assertions that would...
...
        Surviving mutants (5 of 6)
            M003 [relational] line 3: `percent < 0` -> `percent <= 0`
                --- docs/examples/test_audit/2_real_asserts/pricing.py
                +++ docs/examples/test_audit/2_real_asserts/pricing.py (mutant)
                @@ -2,3 +2,3 @@
                     """The price in cents after ``percent`` per cent off."""
                -    if percent < 0 or percent > 100:
                +    if percent <= 0 or percent > 100:
                         raise ValueError("percent must be between 0 and 100")
...
```

Every surviving mutant is a bug that the tests would let through. With `percent <= 0`, a 0%
discount raises an error, and no test notices, because no test tries 0. Tests for 0, 100, a
negative percent and one where the rounding matters kill all 23 mutants
([manual 7.6](docs/MANUAL.md#76-check-that-your-tests-can-catch-bugs) walks through the fix).
In CI, `--changed-only` or `--base origin/main` limits the audit to what a pull request changed.

### 3. Audit a good contract

[`examples/withdraw.py`](examples/withdraw.py) is the contract from the product spec:

```python
from custodes import ensures, requires


@requires("balance >= 0")
@requires("amount > 0")
@ensures("result >= 0")
@ensures("implies(amount <= balance, result == balance - amount)")
@ensures("implies(amount > balance, result == balance)")
def withdraw(balance: int, amount: int) -> int:
    if amount <= balance:
        return balance - amount
    return balance
```

```console
$ uv run custodes audit examples/withdraw.py
Custodes 0.1.0: 1 function audited in 1 file
...
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: running it on 50 sampled valid inputs agrees with the proof
Mutation analysis (symbolic): MKS 1.00 (8/8) meets the threshold 0.85
...
        WARNING  REDUNDANT_CLAUSE  in `withdraw`
            The postcondition `result >= 0` (line 15) is redundant: given the
            preconditions it is implied by the other postconditions, ...

Verdict: PASSED
$ echo $?
0
```

Z3 proved the implementation correct for all inputs, and running it on 50 sampled inputs agrees
with the proof. The contract rejects all 8 mutants of the body. The one warning is real:
`result >= 0` follows from the other two postconditions.

### 4. Audit a weak contract

[`examples/weak_withdraw.py`](examples/weak_withdraw.py) keeps only `@ensures("result >= 0")`:

```console
$ uv run custodes audit examples/weak_withdraw.py
...
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: running it on 50 sampled valid inputs agrees with the proof
Mutation analysis (symbolic): MKS 0.12 (1/8) is below the threshold 0.85
    8 candidates, 8 evaluated: 1 killed, 7 survived, 0 equivalent, 0 undecided,
    0 unknown
    Surviving mutants (5 of 7)
        M002 [branch, symbolic] line 16: `if amount <= balance` -> `if False`
            ...
            witness: balance=1, amount=1 -> reference=0, mutant=1
        ...
        M004 [return, symbolic] line 17: `return balance - amount` -> `return 0`
            ...
            witness: balance=2, amount=1 -> reference=1, mutant=0
...
        WARNING  UNDERSPECIFIED_OUTPUT  in `withdraw`
            The postconditions allow more than one return value: for balance=0,
            amount=1 both result=0 and result=1 satisfy every postcondition. ...
        WARNING  WEAK_SPEC  in `withdraw`
            The contract of `withdraw` is weak: mutation kill score 0.12 (1/8)
            is below the threshold 0.85. ...

Verdict: FAILED
    - `withdraw`: mutation kill score 0.12 is below the minimum 0.85
$ echo $?
1
```

The implementation verifies, but so does `return 0`. Each witness is a concrete input on which a
wrong implementation passes the contract.

### 5. Catch a vacuous contract

```bash
cat > vacuous.py <<'EOF'
from custodes import ensures, requires


@requires("amount > balance")
@requires("amount <= balance")
@ensures("result == balance - amount")
def withdraw(balance: int, amount: int) -> int:
    return balance - amount
EOF
uv run custodes audit vacuous.py
```

```console
...
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: no, the implementation could not be run (see PROOF_UNCHECKED)
Mutation analysis: not run
...
        CRITICAL  VACUOUS_PRECONDITION  in `withdraw`
            No input satisfies the preconditions: `amount > balance` (line 4)
            and `amount <= balance` (line 5) contradict each other. Every
            implementation satisfies this spec vacuously; the remaining checks
            were skipped.
...
        INFO  PROOF_UNCHECKED  in `withdraw`
            Z3's proof that `withdraw` satisfies its contract could not be
            cross-checked by running the implementation: no valid inputs found:
            sampling found no input that satisfies the preconditions and domain
            bounds. The verdict rests on the symbolic proof alone.
...
Verdict: FAILED
    - VACUOUS_PRECONDITION in `withdraw`: No input satisfies the preconditions:
      `amount > balance` (line 4) and `amount <= balance` (line 5) contradict
      each other. Every implementation satisfies this spec vacuously; the
      remaining checks were skipped.
```

The exit code is 1. Engine 4 still says `VERIFIED_PROVEN`, which is the point: with no valid
input, any implementation is "correct". There is also no input to run it on, so the proof is
not cross-checked (`PROOF_UNCHECKED`).

### 6. A function with a loop

Loops are outside the symbolic subset, so Engines 4 and 2 run the code on sampled valid inputs
instead:

```bash
cat > triangle.py <<'EOF'
from custodes import ensures, requires


@requires("0 <= n <= 50")
@ensures("result == n * (n + 1) // 2")
def triangle(n: int) -> int:
    total = 0
    for i in range(n + 1):
        total += i
    return total
EOF
uv run custodes audit triangle.py
```

```console
...
Implementation: VERIFIED_BOUNDED (dynamic)
    dynamic because: line 8: loops are not supported (only loop-free code is
    translated symbolically)
    samples: 51 tested, 0 not run, 0 inconclusive
Mutation analysis (dynamic): MKS 1.00 (10/10) meets the threshold 0.85
...
Verdict: PASSED
```

`VERIFIED_BOUNDED` is evidence from 51 executions, not a proof. Two `SYMBOLIC_FALLBACK` INFO
findings say so.

### 7. Diff two specs (intent drift)

```console
$ uv run custodes diff examples/withdraw.py examples/withdraw.smt2
Spec diff: spec A `withdraw` vs spec B `withdraw` ...
Verdict: EQUIVALENT
...
$ uv run custodes diff examples/withdraw.py examples/weak_withdraw.py
Spec diff: spec A `withdraw` vs spec B `withdraw` ...
Verdict: INEQUIVALENT
...
Postcondition disagreement
    input: balance=0, amount=1
    output: result=1
    spec A (`withdraw`): FORBIDS
    spec B (`withdraw`): ALLOWS
...
```

The first diff compares the Python contract with its SMT-LIB2 translation; Z3 proves them
equivalent (exit 0). The second finds an input where the weak spec accepts a wrong result. An
amount of 1 is not covered by a balance of 0, so the full contract requires the balance (0)
back, while the weak one also allows 1 (exit 1).

### 8. Machine-readable output

```console
$ uv run custodes audit examples --output report.sarif
Custodes 0.1.0: FAILED; 3 functions in 3 files; findings: 0 critical, 4 warning, 0 info; SARIF report written to report.sarif
$ uv run custodes audit examples/weak_withdraw.py --format json
{
  "tool": "custodes",
  "version": "0.1.0",
  "files": [
    "examples/weak_withdraw.py"
  ],
  "functions": [
  ...
  "errors": [],
  "min_mks": 0.85,
  "passed": false,
  "failure_reasons": [
    "`withdraw`: mutation kill score 0.12 is below the minimum 0.85"
  ]
}
```

Both commands exit 1, because `weak_withdraw.py` fails the gate.

### 9. Run the offline self-test

```console
$ uv run custodes bench --evaluate-traps
Benchmark suite `starter`: 25 tasks, traps evaluated ...
...
Gold pass rate: 100.0% (25/25 gold specs scored 1.0)
Trap catch rate: 100.0% (75/75 traps caught)
Wall time: 87.6 s

Verdict: PASS
```

## Writing contracts

### Decorators

```python
from custodes import ensures, invariant, requires, spec_meta
```

| Decorator | Meaning |
|---|---|
| `@requires("expr")` | Precondition over the parameters. Stackable. |
| `@ensures("expr")` | Postcondition over the parameters and `result`. Stackable. |
| `@invariant("expr")` | A postcondition. Every engine treats it exactly like `@ensures` (ADR 0003); finding messages call it "the invariant", and the contract listing and the JSON list it with the postconditions. |
| `@spec_meta(nondeterministic=False, domain_bounds=None)` | `nondeterministic=True` skips the `UNDERSPECIFIED_OUTPUT` check, for functions that may legitimately return several results. `domain_bounds={"n": (lo, hi)}` restricts `int` parameters to inclusive ranges. The bounds are conjoined to every query about the spec. |

Decorators stack in any order, and clauses are recorded in source order. Custodes reads contracts
**statically**: the analysis parses the file with `ast` and never imports or executes it to read
the spec. A module-level `def` is audited when it has at least one clause. A contract Custodes
does not audit (on a method, a nested function, a function defined inside a module-level `if`,
`try`, `with`, `for` or `while` block, or applied without `@`) is a CRITICAL `UNSUPPORTED_SPEC`
load error that names the function (`Account.withdraw`), so the gate fails instead of skipping
it. So is a contracted function that the module may rebind (defined twice, or declared `global`
in any function). Besides the plain import (also `import custodes as cu` with `@cu.ensures`),
an alias (`pre = requires`), a decorator variable (`positive = ensures("result > 0")`, used as
`@positive`) and the `try: from custodes import ...` / `except ImportError:` fallback are read
as contracts. Module-level constants (`NAME = <int|float|bool|str literal>` that the module
never rebinds) can be used in clauses and are inlined.

At run time the decorators cost nothing: they return the original function with the contract
attached as metadata. With `CUSTODES_RUNTIME_CHECK=1` set when the module is imported, every
call is checked and a failed clause raises `ContractViolation`
([example](docs/USAGE.md#runtime-contract-checks)).

### Already using icontract or deal?

`custodes audit src --libraries icontract,deal` reads their decorators where they are, with no
rewrite: `@icontract.require(lambda x: x > 0)`, `@icontract.ensure(lambda result, x: ...)`,
`@deal.pre`, `@deal.post` and `@deal.ensure`. Each lambda becomes a clause and goes through every
check. A contract that Custodes cannot read is a CRITICAL `UNSUPPORTED_SPEC` finding, and the
function is not audited, never partly. That covers a condition that is not a lambda, `OLD`, and
`@deal.raises`. Without the option, the report counts the functions it left out and names the
option that reads them ([reference 5.5](docs/REFERENCE.md#55-contracts-written-with-icontract-or-deal),
[ADR 0026](docs/adr/0026-icontract-and-deal-contracts.md)).

### Docstring form

Instead of decorators, a docstring can carry `requires:`, `ensures:` and `invariant:` lines,
optionally with a leading colon (`:ensures:`). Lines indented deeper than a clause line continue
it (a tab moves to the next multiple of 8 columns, as in Python's docstring rules). A `#` comment
ends at the end of its own line:

```python
MAX_FEE = 50


def fee(amount: int) -> int:
    """Flat 1% fee, capped.

    requires: amount >= 0
    ensures: result == min(amount // 100, MAX_FEE)
    :ensures: 0 <= result
        and result <= MAX_FEE
    """
    return min(amount // 100, MAX_FEE)
```

`custodes audit` reads this as one precondition and two postconditions. It passes, with a
`REDUNDANT_CLAUSE` warning for the second postcondition.

### Types

| Python annotation | Z3 sort | Notes |
|---|---|---|
| `int` | `Int` | Unbounded mathematical integers, as in Python. |
| `float` | `Real` | **Abstraction:** exact real arithmetic. Rounding, `inf` and `nan` are not modelled; of overflow, only the `OverflowError` of converting an `int` of magnitude 2**1024 - 2**970 or more to `float` is. Every report on such a spec carries a `FLOAT_ABSTRACTION` INFO finding. Witnesses are replayed in Python, and a disagreement is reported as `WITNESS_REPLAY_MISMATCH`. A proof is cross-checked by running the implementation; a contradiction makes it `VIOLATED` (`PROOF_CONTRADICTED`). |
| `bool` | `Bool` | |
| `str` | `String` | Z3 characters end at U+2FFFF, Python's at U+10FFFF. A `STRING_ABSTRACTION` INFO finding says so. |
| `list[T]`, `T` one of the above | `Seq(T)` | `List[T]` works too. Nested lists are not supported. |

Parameters must be plain positional parameters with annotations, and the return type must be
annotated. `result`, `implies`, `iff`, `xor`, `forall`, `exists` and the builtin names below are
reserved.

### Clause grammar

Clauses are Python expressions, parsed with `ast` (never `eval`):

| Category | Supported |
|---|---|
| Literals and names | `int`, `float`, `bool`, `str` literals; parameters; `result` (postconditions only); module constants; quantifier variables |
| Arithmetic | `+ - * / // %`, unary `-` and `+`, `**` with a literal integer exponent 0..16. `/` is real division; `//` and `%` follow Python's floor semantics. `+` also concatenates `str` and `list`. |
| Comparison | `== != < <= > >=`, chains such as `0 <= i < len(xs)`, `in` / `not in` (substring, list membership) |
| Logic | `and`, `or`, `not`, `implies(a, b)`, `iff(a, b)`, `xor(a, b)` |
| Conditional | `a if cond else b` |
| Builtins | `abs(x)`, `min(a, b, ...)` and `max(a, b, ...)` with two or more arguments, `len(x)`, `int(x)` (truncation), `float(x)`, `bool(x)` |
| Indexing | `xs[i]`, `s[i]`, including negative indices |
| Bounded quantifiers | `forall("i", lo, hi, body)` and `exists("i", lo, hi, body)` over `lo <= i < hi`; they nest |

For example, this module passes `custodes audit` with MKS 1.00 for every function. `maximum`
has a loop, so it is `VERIFIED_BOUNDED`; the other three are `VERIFIED_PROVEN`:

```python
from custodes import ensures, requires


@requires("len(xs) > 0")
@ensures('forall("i", 0, len(xs), xs[i] <= result)')
@ensures('exists("i", 0, len(xs), xs[i] == result)')
def maximum(xs: list[int]) -> int:
    best = xs[0]
    for x in xs:
        if x > best:
            best = x
    return best


@ensures("iff(result, n % 2 == 0)")
def is_even(n: int) -> bool:
    return n % 2 == 0


@ensures("result == xor(a, b)")
def differ(a: bool, b: bool) -> bool:
    return a != b


@requires("balance >= 0 and amount > 0")
@ensures("implies(amount <= balance, result == balance - amount)")
@ensures("implies(amount > balance, result == balance)")
def withdraw(balance: int, amount: int) -> int:
    return balance - amount if amount <= balance else balance
```

Anything else is rejected with an error that names the construct: slices, comprehensions,
`None`, calls such as `sorted(xs)` or `math.sqrt(y)`, `x ** y` with a non-literal exponent, and
expressions nested deeper than 32 levels. In a condition position, a non-`bool` value is read
with Python truthiness (`v != 0`, or `len(v) != 0` for `str` and `list`).

**What `result` means.** In a postcondition, `result` is the function's return value, of the
declared return type. The engines treat it as an unknown of that type. "The spec allows
`result = r` for input `x`" means that every postcondition holds for `x` and `r`.

**A clause holds iff it evaluates without error and is true** (ADR 0002). `xs[0] > 0` does not
hold for an empty list, and `a // b == q` does not hold for `b == 0`. So a precondition that would
raise rejects the input, and a postcondition that would raise rejects the output.
`implies(a, b)` short-circuits, so `implies(len(xs) > 0, xs[0] > 0)` is safe. A clause that can
raise on inputs its predecessors accept gets a `PARTIAL_CLAUSE` warning.

## SMT-LIB2 specs

The SMT-LIB2 adapter loads `.smt2` and `.smt` files, so specs written in SMT-LIB2 can be audited
and diffed. The block markers and clause names below are Custodes' own convention on top of
SMT-LIB2, not raw SMT-LIB2: a function needs a `(declare-const result <sort>)`, and uninterpreted
functions (`declare-fun` with arguments), `declare-sort` and datatypes are rejected. Verification
conditions that Dafny, Verus or Lean emit use those constructs, so they need a translation step
into this convention first; that interop has not been built or tested.
One file can hold several functions. [`examples/withdraw.smt2`](examples/withdraw.smt2) is the
`withdraw` contract:

```smt2
(set-logic ALL)
(set-info :custodes-function "withdraw")     ; starts a function block
(declare-const balance Int)                  ; parameters, in order
(declare-const amount Int)
(declare-const result Int)                   ; the return value
(assert (! (>= balance 0) :named pre_balance_nonneg))
(assert (! (> amount 0) :named pre_amount_pos))
(assert (! (>= result 0) :named post_nonneg))
(assert (! (=> (<= amount balance) (= result (- balance amount))) :named post_debit))
(assert (! (=> (> amount balance) (= result balance)) :named post_refuse))
```

The convention:

- `(set-info :custodes-function "name")` starts a function block. A file without one is a single
  block named after the file.
- The `declare-const`s (or nullary `declare-fun`s) are the parameters, in order. Supported sorts:
  `Int`, `Real`, `Bool`, `String` and sequences of these, such as `(Seq Int)`.
  `(declare-const result <Sort>)` is required and gives the return type.
- An assertion named `pre_…` or `requires_…` is a precondition and must not mention `result`. One
  named `post_…` or `ensures_…` is a postcondition. Any other assertion is a postcondition if it
  mentions `result`, else a precondition.
- `(set-info :custodes-domain-bounds "balance 0 1000; amount 1 500")` adds domain bounds for
  `Int` parameters. `(set-info :custodes-nondeterministic "true")` marks the function
  nondeterministic.
- Non-recursive `define-fun`/`define-const` helpers are expanded, and `push`/`pop` scope
  assertions. `check-sat`, `get-model`, `set-logic`, `set-option` and similar commands are
  ignored.
- Datatypes, uninterpreted functions, `declare-sort`, `define-fun-rec` and `match` are errors.

An SMT-LIB2 spec has no implementation: Engine 4 reports `NOT_APPLICABLE` and Engine 2 does not
run. Engine 1 and `diff` work as for Python, and a Python spec can be diffed against an SMT-LIB2
spec.

## CLI reference

Every command has `--help`. `--timeout-ms` (default 5000, range 1 to 2³²−1) is the per-query Z3
timeout; `audit`, `audit-tests`, `diff`, `disambiguate` and `bench` accept it.

**Exit codes**, the same for every command:

| Code | Meaning |
|---|---|
| `0` | Passed: the audit gate passed, the specs are proved equivalent, the candidates agree, or the benchmark passed. |
| `1` | The check ran and the gate failed: findings, specs not proved equivalent (`INEQUIVALENT` or `UNKNOWN`), candidates that disagree, a missed trap. |
| `2` | Usage, load or internal error: bad options, a missing `diff` file, nothing could be loaded (for `audit`: every path was missing or failed to load), the LLM is unavailable, the output could not be written (stdout closed by its reader, a broken pipe), or a bug (printed with its traceback). Exit 1 never means a crash. |

### `custodes audit PATH...`

Audits every spec'd function in the given `.py`, `.smt2` and `.smt` files and directories.
Directories are searched recursively in sorted order; hidden directories, `__pycache__` and
symbolic links to directories are skipped. A path that does not exist or cannot be read (no
permission, a name that is too long) is a CRITICAL load error, and the other paths are still
audited. Each function goes through Engine 1, then Engines 4 and 2 if it has an implementation.
Engine 2 is skipped after a CRITICAL Engine 1 finding.

| Option | Default | Meaning |
|---|---|---|
| `-f, --format terminal\|json\|sarif` | from `--output`'s suffix, else `terminal` | `json`: the report's fields plus `passed` and `failure_reasons`. `sarif`: SARIF 2.1.0. |
| `-o, --output FILE` | stdout | Write the report to `FILE` and print a one-line summary. A `.sarif` file gets SARIF and a `.json` file JSON, unless `--format` is given. |
| `--min-mks FLOAT` | `0.85` | Minimum mutation kill score, from 0 to 1. |
| `--fn NAME` | all | Audit only the functions with this name. |
| `--max-mutants N` | `50` | Mutants evaluated per function (at least 1). |
| `--samples N` | `200` | Inputs sampled per function in dynamic mode. |
| `--seed N` | `42` | Seed for Z3 and the input samplers (0 to 2³²−1). |
| `--timeout-ms N` | `5000` | Per-query Z3 timeout. |
| `--libraries LIST` | none | Also read icontract and/or deal contracts (`--libraries icontract,deal`). |
| `--changed-only` | off | Audit only the files that changed since `HEAD` (staged, unstaged, untracked). |
| `--base REF` | none | Audit only the files changed since the merge base of `REF` and `HEAD` (a pull request's target branch). |
| `--sandbox-mode MODE` | `auto` | A weaker isolation than the platform's ([Install](#install)). |

**The CI gate.** The audit passes (exit 0) unless `failure_reasons` lists something:

- a CRITICAL finding, including a file or a contract that could not be loaded or is not audited
  (`UNSUPPORTED_SPEC`);
- a hard-gate Engine 1 check (vacuous precondition, unsatisfiable spec, tautological
  postcondition) that Z3 could not decide;
- an implementation that is not verified (`VIOLATED` or `UNKNOWN`; SMT-LIB2 specs without an
  implementation are exempt);
- a mutation kill score below `--min-mks`;
- undecided mutants that could bring the score below `--min-mks`, that is
  `killed / (killed + survived + unknown) < min_mks`.

WARNING and INFO findings alone do not fail the gate. The exit code is 2 when nothing could be
audited: every input failed to load, or `--fn` matched nothing. An audit that finds no spec'd
function passes, with a warning on stderr.

**Only what changed.** On a code base with old findings, `--base origin/main` (or
`--changed-only` locally) gates the files a branch touches and leaves the rest alone. The report
says `changes: 2 changed files audited, 31 unchanged skipped (compared with origin/main at …)`.
When no changed file is among the paths, the verdict is `NO_TARGETS` (exit 0), never a silent
`PASSED`. Outside a git repository, or with a ref that does not exist, the command stops with an
error (exit 2) ([ADR 0025](docs/adr/0025-incremental-runs-and-action-modes.md)).

### `custodes audit-tests TESTS_PATH...`

Audits a pytest/unittest suite: do the tests check anything? Static checks on every test
function (AST and Z3, nothing is run): `NO_ASSERTIONS` and `TAUTOLOGICAL_ASSERTION` (CRITICAL),
`BROAD_EXCEPTION_SWALLOW`, `OVER_MOCKED_TEST` and `TRIVIAL_HYPOTHESIS_ASSUME` (HIGH). With
`--target`, mutation testing: each function under `--target` that a test file explicitly imports
is mutated, and only the test files that use it run against each mutant, with pytest in a fresh
interpreter (the mutant is served from memory under its file's own path; no file is written). A
kill score below `--min-mks` is a HIGH `WEAK_TEST_SUITE` finding. A mutant run that times out,
cannot collect the tests, crashes or fails before it imports the mutated file is `UNKNOWN`, never
killed.

| Option | Default | Meaning |
|---|---|---|
| `--target PATH` | none | The code under test (file or directory); enables mutation testing. |
| `-f, --format text\|terminal\|json\|sarif` | from `--output`'s suffix, else `text` | `text` is the terminal report. |
| `-o, --output FILE` | stdout | Write the report to `FILE` and print a one-line summary. |
| `--min-mks FLOAT` | `0.85` | Minimum kill score per target function. |
| `--no-mutation` | off | Static checks only, even with `--target`. |
| `--fail-on critical\|high\|warning` | `high` | Least serious finding severity that fails the gate (the `--min-mks` rule applies whatever it is). |
| `--max-mutants N` | `50` | Mutants per target function. |
| `-j, --jobs N` | `1` | Test runs at the same time (above 1, tests must not share files in the project directory). |
| `--python EXE` | this interpreter | Interpreter that runs the tests (needs pytest). |
| `--test-timeout S` | `300` | Limit of the baseline run; a mutant run gets `max(10, 3 × baseline + 5)`, at most this. |
| `--memory-mb N` | `4096` | Address-space limit of a test run (Linux only). |
| `--seed N` | `42` | Seed for Z3 and Hypothesis. |
| `--changed-only`, `--base REF` | off | Check only the changed test files, and mutation-test only the functions of changed target files (with every test that uses them). |
| `--sandbox-mode MODE` | `auto` | A weaker isolation than the platform's. |

`# custodes: ignore[KIND]` on a test's line, `def` line or at the top of its body suppresses a
finding (it is still reported). Exit codes: 0 passed, 1 gate failed, 2 no test file could be
read. Details: [reference 7.3](docs/REFERENCE.md#73-custodes-audit-tests-tests_path).

### `custodes diff FILE_A FILE_B`

Runs Engine 3 on two specs, Python or SMT-LIB2 in any combination, and prints the
distinguishing witnesses. Spec B's parameters are matched to spec A's **by position**.

| Option | Default | Meaning |
|---|---|---|
| `--fn NAME` | none | The function to compare. Without it, each file must hold exactly one spec'd function. |
| `-f, --format terminal\|json` | `terminal` | |
| `--timeout-ms N` | `5000` | |

Exit 0 only when the specs are proved `EQUIVALENT`.

### `custodes disambiguate --req TEXT --sig TEXT`

Needs the `[llm]` extra and credentials. It asks an LLM for several independent candidate specs
for one requirement and rejects invalid ones: parse errors, generation errors and Engine 1
hard-gate failures. It clusters the rest by proved equivalence (Engine 3). For each pair of
clusters it asks a concrete question, such as "When balance=0 and amount=10, should result=-10 be
allowed?".

```bash
uv run custodes disambiguate \
  --req "Withdraw amount from balance; refuse (return the balance) when it is not covered." \
  --sig "def withdraw(balance: int, amount: int) -> int"
```

| Option | Default | Meaning |
|---|---|---|
| `--samples N` | `5` | Candidate specs to generate. |
| `--model NAME` | `claude-opus-5-5` | The model-name prefix picks the provider: `claude` uses the Anthropic SDK; `gpt`, `o1`, `o3` and `o4` use the OpenAI SDK. |
| `-f, --format terminal\|json` | `terminal` | |
| `--timeout-ms N` | `5000` | |

Credentials are resolved by the provider SDK. For Claude models that means `ANTHROPIC_API_KEY`,
`ANTHROPIC_AUTH_TOKEN` or a profile written by `ant auth login`; for OpenAI models,
`OPENAI_API_KEY`. Without the package or credentials the command exits 2 with a message that says
what is missing. Otherwise it exits 0 when every valid candidate falls into one cluster, and 1
when the candidates disagree or none is valid. LLM sampling is **not** deterministic; everything
after generation is. The LLM paths are tested with fake clients and with the real SDKs talking to
a local fake transport; they have not been run against the live Anthropic or OpenAI APIs.

### `custodes bench`

Scores a benchmark suite with the RLVR reward (see [Benchmark](#benchmark)).

| Option | Default | Meaning |
|---|---|---|
| `--suite NAME\|FILE.jsonl` | `starter` | A suite shipped in `custodes/bench/datasets`, or the path of a `.jsonl` suite. |
| `--evaluate-traps` | off | Also score every planted trap; each must be caught. |
| `-j, --jobs N` | usable CPUs, at most 4 | Tasks in parallel, each in a fresh interpreter. `1` runs them in this process. |
| `--model NAME` | none | Score LLM-generated candidate specs instead of the gold specs (needs the `[llm]` extra). Cannot be combined with `--evaluate-traps`. |
| `--samples N` | `5` | Candidates per task; only with `--model`. |
| `-f, --format terminal\|json` | `terminal` | JSON includes `passed` and `failure_reasons`. |
| `--timeout-ms N` | `5000` | |
| `--report-md PATH` | none | Also write a Markdown report: failure modes, every task, surviving mutants, and the versions, seed and limits that reproduce the run. The same run gives the same bytes; set `SOURCE_DATE_EPOCH` to fix its time too. |

Without `--model`, it exits 0 when every gold spec scores exactly 1.0 and, with
`--evaluate-traps`, every trap is caught and every test-suite task is judged as planted;
otherwise it exits 1. With `--model`, it exits 0 once
every task is scored. It exits 2, after printing the report, if a task could not be generated or
scored.

### `custodes mcp`

Starts the MCP stdio server; see [Claude Code](#claude-code-mcp-server-and-plugin). It takes no options.

## The four engines

Notation: `x` are the parameters and `r` is a fresh value of the return type. `D(x)` is the domain
constraint from `domain_bounds` (true if there are none). `P(x)` is the conjunction of the
preconditions and `Q(x, r)` the conjunction of the postconditions; a Python clause *holds* iff it
is defined (would not raise) and true. For an implementation `F`, `F.returns(x)` means that the
call returns normally with a value of the declared type, and `F(x)` is that value.

**Every query handles `SAT`, `UNSAT` and `UNKNOWN` explicitly.** An `UNKNOWN` (a timeout, or
incomplete quantifier reasoning) becomes a `SOLVER_UNKNOWN` warning, an undecided verdict or a
dynamic fallback. It is never counted as a pass.

**Bounded-quantifier retry** (ADR 0007). When an unbounded query over quantified clauses comes
back `UNKNOWN`, the engines retry it with every `forall`/`exists` expanded exactly over at most
`quantifier_bound` indices (default 8). The retry adds a side condition that each quantifier's
range really is that short. A `SAT` from the retry is therefore a genuine witness, and it is
replayed like any other. An `UNSAT` from the retry proves nothing and is reported as `UNKNOWN`
("no witness with quantifier ranges <= 8"). Proofs come only from the unbounded query.

### Engine 1: vacuity, consistency and tightness (`engines/vacuity.py`)

The checks run in this order:

| # | Check | Query | Finding when | Severity |
|---|---|---|---|---|
| 1 | `VACUOUS_PRECONDITION` | `SAT(D ∧ P)` | UNSAT: no valid input exists. A minimal conflicting subset is reported and Engine 1 stops. | CRITICAL |
| 2 | `UNSATISFIABLE_SPEC` | `SAT(D ∧ P ∧ Q(r))` | UNSAT: no output is acceptable for any valid input. | CRITICAL |
| 3 | `TAUTOLOGICAL_POSTCONDITION` | `SAT(D ∧ P ∧ ¬Q(r))` | UNSAT: every return value satisfies the spec (always so with no postcondition). | CRITICAL |
| 4 | `REDUNDANT_CLAUSE` | precondition `i`: `SAT(D ∧ ⋀ₖ≠ᵢ Pₖ ∧ ¬Pᵢ)`; postcondition `j`: `SAT(D ∧ P ∧ ⋀ₖ≠ⱼ Qₖ ∧ ¬Qⱼ)`; only for lists of more than one clause | UNSAT: the clause is implied by the others. Interchangeable duplicates and guards (`b != 0` before `a // b > 0`) are named as such. | WARNING |
| 5 | `UNDERSPECIFIED_OUTPUT` | `SAT(D ∧ P ∧ Q(r₁) ∧ Q(r₂) ∧ r₁ ≠ r₂)`; skipped for `nondeterministic=True` | SAT: one input allows two results; the witness shows both. | WARNING |
| 6 | `PARTIAL_CLAUSE` (added to the product spec, ADR 0002) | precondition `i`: `SAT(D ∧ ⋀ₖ<ᵢ Pₖ ∧ ¬defined(Pᵢ))`; postcondition `j`: `SAT(D ∧ P ∧ ⋀ₖ<ⱼ Qₖ ∧ ¬defined(Qⱼ))`; Python clauses that can raise only | SAT: the clause raises in Python on inputs its predecessors accept. | WARNING |

Checks 1–3 are the **hard gate**: if one of them is `UNKNOWN`, the CI gate fails. Witnesses are
replayed with the concrete evaluator, and a disagreement adds `WITNESS_REPLAY_MISMATCH`.

### Engine 2: mutation audit (`engines/mutation.py`)

Engine 2 generates up to `max_mutants` (default 50) single-point mutants of the function body, in
a fixed order:

| Family | Mutations |
|---|---|
| arithmetic | `+`→`-`, `+`→`*`, `-`→`+`, `*`→`//`, `//`→`*` |
| relational | `<`→`<=`, `<`→`>`, `<=`→`<`, `>`→`>=`, `>`→`<`, `>=`→`>`, `==`→`!=`, `!=`→`==` |
| constant | integer literal `c` → `c + 1`, `c - 1`, `0` |
| branch | `if`/`elif`/conditional-expression test → `True`, → `False` |
| boolean | `and`↔`or`, `not x` → `x` |
| return | `int`: `return 0`, `return e + 1`; `float`: `return 0.0`, `return e + 1`; `bool`: `return not e`; `str` and `list`: none |

A mutant `M` is behaviourally distinct from the original `F` on `x` when one of them returns
normally and the other does not, or both return different values (`Distinct(x)`). Each mutant is
classified as follows:

| Mode | Query or rule | Classification |
|---|---|---|
| Symbolic: equivalence | `D ∧ P ∧ Distinct(x)` | UNSAT → `EQUIVALENT` (excluded from the score) |
| Symbolic: survival | `D ∧ P ∧ M.returns ∧ (¬F.returns ∨ F(x) ≠ M(x)) ∧ Q(x, M(x))` | SAT → `SURVIVED`, with witness `x*`, `F(x*)`, `M(x*)`; UNSAT → `KILLED` (a proof) |
| Dynamic (`F` does not translate, for example because it has loops, or a symbolic query was `UNKNOWN`) | `F` and every `M` run in the sandbox on the same sampled valid inputs (default 200) | `SURVIVED` if on some distinguishing input `M` returns a value that satisfies `Q`; else `KILLED` if a distinguishing input exists (`M` raises, times out or violates `Q`); else `UNKNOWN` if nothing could be compared; else `UNDECIDED_OR_EQUIVALENT` |

**Mutation kill score:** `MKS = killed / (killed + survived)`. Below `min_mks` (default 0.85), a
`WEAK_SPEC` warning lists up to five survivors with their diffs and witnesses. The gate also uses
the lower bound `killed / (killed + survived + unknown)`, so undecided mutants cannot make a spec
pass. Symbolic survivors are replayed in the sandbox. Verdicts on `float` code that rest on the
Real abstraction are cross-checked by running the mutants in Python.

### Engine 3: equivalence and intent drift (`engines/equivalence.py`)

Specs `A = (P_a, Q_a)` and `B = (P_b, Q_b)` share the input symbols (B's parameters by position)
and one result `r`, with `D = D_a ∧ D_b`:

| Query | Formula | SAT means |
|---|---|---|
| Precondition | `D ∧ (P_a ⊕ P_b)` | an input that exactly one spec accepts: `PRECONDITION_DISAGREEMENT` with ACCEPTS/REJECTS |
| Postcondition | `D ∧ P_a ∧ P_b ∧ (Q_a(r) ⊕ Q_b(r))` | a valid input and output that one spec allows and the other forbids: `POSTCONDITION_DISAGREEMENT` with ALLOWS/FORBIDS |
| Shared domain | `D` | (UNSAT means the `domain_bounds` do not overlap, so nothing can be compared) |

Both disagreement queries always run. The result is `EQUIVALENT` iff both are UNSAT and the
shared domain is satisfiable, `INEQUIVALENT` if either is SAT, and `UNKNOWN` otherwise.
`check_implication` decides whether `Q_a` implies `Q_b` on the shared valid domain. It answers
`UNKNOWN`, never `UNSAT`, when that domain is empty. `cluster_specs` groups K candidates into
equivalence classes, reports `agreement_rate = |largest cluster| / K`, and phrases one
`DisambiguationQuestion` per pair of clusters.

### Engine 4: implementation verifier (`engines/verifier.py`)

| Mode | Query or rule | Outcome |
|---|---|---|
| Symbolic, query 1 | `D ∧ P ∧ ¬F.returns` | SAT → `VIOLATED`: the function raises, fails an `assert`, falls off the end or returns the wrong type on a valid input |
| Symbolic, query 2 | `D ∧ P ∧ F.returns ∧ r = F(x) ∧ ¬Q(x, r)` | SAT → `VIOLATED`, with the counterexample and the failing clauses |
| Symbolic, both UNSAT | | `VERIFIED_PROVEN`: proved for all inputs, in the theory |
| Cross-check of a proof | the function runs in the sandbox on up to 50 sampled valid inputs | a sample that breaks the contract → `VIOLATED` (dynamic) with a `PROOF_CONTRADICTED` WARNING that names the cause (the float abstraction, a character above U+2FFFF, a timeout, or a model that does not match the code); no sample could run → still `VERIFIED_PROVEN`, with a `PROOF_UNCHECKED` INFO |
| Dynamic (the body does not translate, or a query was `UNKNOWN`) | the function runs in the sandbox on sampled valid inputs: boundary values, Z3-guided models, seeded random values | `VIOLATED` with the smallest counterexample; else `VERIFIED_BOUNDED` (never `PROVEN`); `UNKNOWN` without a conclusive sample |

Symbolic translation covers loop-free bodies built from assignments (plain, annotated, augmented
and tuple), `if`/`elif`/`else`, `return`, `raise` and `assert`. Two list parameters of the same
type may be the same object (`f(a, a)`), and the translation models that. Loops, calls to
non-builtin functions, list literals, other statements, and modules whose code can change at run
time what a name refers to (`builtins.abs = ...`, `globals()`, `setattr`, `sys.modules`) fall
back to the dynamic mode with a `SYMBOLIC_FALLBACK` INFO finding. `IMPL_VIOLATION` is CRITICAL;
`IMPL_UNVERIFIED`, a WARNING, marks an `UNKNOWN` verdict.

## GitHub Action and SARIF

This repository is also a GitHub Action ([`action.yml`](action.yml)). It installs Custodes,
audits the paths you give, uploads the findings to GitHub code scanning (which shows them as
inline annotations), and then fails the job if the CI gate failed:

```yaml
name: Custodes

on:
  push:
    branches: [main]
  pull_request:

permissions:
  contents: read
  security-events: write   # to upload the SARIF report
  actions: read            # private repositories only: the upload reads the workflow run

jobs:
  custodes:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          persist-credentials: false
      - uses: saliAlavi/custodes@v0.1.0
        with:
          paths: src/specs          # files or directories, separated by spaces or newlines
          args: --min-mks 0.9       # optional: extra `custodes audit` options
```

To audit the test suite as well, and in pull requests only what the pull request changed:

```yaml
      - uses: actions/checkout@v7
        with:
          persist-credentials: false
          fetch-depth: 0            # base-ref needs the history
      - uses: saliAlavi/custodes@v0.1.0
        with:
          mode: both                # audit (default), audit-tests or both
          paths: src/specs
          tests: tests
          target: src               # mutation-test the code the tests import
          base-ref: ${{ github.event_name == 'pull_request' && format('origin/{0}', github.base_ref) || '' }}
          min-mks: "0.9"
```

| Input | Default | Meaning |
|---|---|---|
| `mode` | `audit` | `audit` (the specs in `paths`), `audit-tests` (the suite in `tests`), or `both`. |
| `paths` | `""` | Files or directories to audit (modes `audit`, `both`), separated by spaces or newlines. Directories are searched recursively. |
| `tests` | `tests` | Test files or directories for `custodes audit-tests` (modes `audit-tests`, `both`). |
| `target` | `""` | The code under test for `audit-tests --target`; empty runs only the static checks of the tests. |
| `base-ref` | `""` | Audit only the files changed since the merge base of this ref and `HEAD` (`--base`). Needs `fetch-depth: 0`. |
| `min-mks` | `""` | Minimum mutation kill score for both commands (default 0.85). |
| `args` | `""` | Extra options for `custodes audit`, separated by spaces. |
| `tests-args` | `""` | Extra options for `custodes audit-tests`, separated by spaces. |
| `sarif-file` | `custodes.sarif` | Where to write the SARIF 2.1.0 report of `audit`. |
| `tests-sarif-file` | `custodes-tests.sarif` | Where to write the SARIF 2.1.0 report of `audit-tests` (uploaded under the category `<category>-tests`). |
| `upload-sarif` | `"true"` | `"false"` writes the report without uploading it, for repositories without code scanning. |
| `category` | `custodes` | The code scanning category. An upload replaces the alerts of the last upload with the same category, so each use of the action in a workflow (each job, matrix leg or step that audits other paths) needs its own. |
| `python-version` | `"3.12"` | The Python version Custodes runs on. |
| `version` | `""` | A Custodes version to install from PyPI. Empty installs Custodes from the action's own source, which matches the ref you pinned. |

The outputs are `exit-code` (0 passed or `NO_TARGETS`, 1 the gate failed, 2 nothing could be
loaded or an internal error; in mode `both` the larger of the two), `audit-exit-code`,
`tests-exit-code`, `sarif-file` and `tests-sarif-file`. With the defaults the action behaves as
earlier versions did. The audit runs offline and needs no API key. The action pins
the actions it uses to commit SHAs. Pin the action itself the same way (`@<commit sha>`) if your
security policy requires it.

[`.github/workflows/custodes-example.yml`](.github/workflows/custodes-example.yml) spells out
the same steps without the action. It audits this repository's examples on every push to `main`
and on every pull request. Its essential steps:

```yaml
      - name: Install Custodes
        run: uv sync --no-dev

      - name: Audit the specifications
        id: custodes
        continue-on-error: true
        run: |
          status=0
          uv run custodes audit examples/withdraw.py examples/withdraw.smt2 \
            --format sarif --output custodes.sarif || status=$?
          echo "exit_code=$status" >> "$GITHUB_OUTPUT"
          exit "$status"

      - name: Upload the SARIF report to Code Scanning
        if: always() && hashFiles('custodes.sarif') != ''
        uses: github/codeql-action/upload-sarif@536ab0cf61cdc964bbc218ac93b5274e7c297b2c # v4.39.7
        with:
          sarif_file: custodes.sarif
          category: custodes
```

A final step fails the job with Custodes' exit code, so the report is uploaded even when the
gate fails. The job needs `security-events: write`, and in a private repository also
`actions: read`. `uv sync --no-dev` installs only Custodes
and its core dependencies (no test tools, no `[llm]` extra). To copy this workflow into another
repository, install Custodes with `pip install custodes` instead, drop the `uv run` prefix, and
replace the two example paths with your spec files or directories. Uploading SARIF needs GitHub
code scanning to be enabled for the repository.

The `action` job of [`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs the action on
this repository's examples on every push and pull request, and the action's script is also
tested locally ([`tests/test_github_action.py`](tests/test_github_action.py)).

The SARIF 2.1.0 log has one rule per finding kind (rule id = kind, for example `WEAK_SPEC`). A file
or function that could not be loaded is a CRITICAL `UNSUPPORTED_SPEC` finding, so its result uses
the `UNSUPPORTED_SPEC` rule, the same id as in the terminal and JSON output. Each finding becomes one
result:

- the level is `error` for CRITICAL, `warning` for WARNING and `note` for INFO;
- the message includes the witness;
- the location is relative to the working directory (`%SRCROOT%`), with a start line;
- partial fingerprints are stable across runs.

The run's properties carry the verdict (`passed`, `failure_reasons`). The test suite validates
the output against the official SARIF 2.1.0 schema.

## Claude Code (MCP server and plugin)

`custodes mcp` runs an MCP server over stdio, so a coding agent can audit its own tests and
specs while it writes them.

**The Claude Code plugin** is the quickest way to use it. It starts the server with
`uvx --from custodes==0.1.0 custodes mcp`, so it needs [uv](https://docs.astral.sh/uv/) on your
`PATH`. It also adds two skills:
- `audit-tests` tells Claude to audit the tests it writes or changes before it says they are
  done. It also says to kill surviving mutants with real assertions, never with trivial ones,
  and never to delete or loosen a test.
- `audit-specs` tells Claude when to audit a contract and how to fix what the audit finds.

```text
/plugin marketplace add saliAlavi/custodes
/plugin install custodes@custodes
```

From a shell, the same is `claude plugin marketplace add saliAlavi/custodes` followed by
`claude plugin install custodes@custodes`. The plugin is in [`plugins/custodes`](plugins/custodes)
and the marketplace in [`.claude-plugin/marketplace.json`](.claude-plugin/marketplace.json). The
plugin passes `claude plugin validate` and installs from a local copy of this repository; it has
not yet been installed from GitHub or used in a Claude Code session.

**Until Custodes is on PyPI**, the plugin's server cannot start, because uvx cannot download
`custodes==0.1.0`. The skills still load. Add the server from GitHub instead:

```bash
claude mcp add --transport stdio --scope user custodes -- \
  uvx --from git+https://github.com/saliAlavi/custodes custodes mcp
```

**Without the plugin**, add the server to a project with the Claude Code CLI. With
`--scope project` this writes a `.mcp.json` at the project root:

```bash
# Custodes installed with pip, `custodes` on PATH:
claude mcp add --transport stdio --scope project custodes -- custodes mcp

# Without installing it, through uv (from GitHub until Custodes is on PyPI):
claude mcp add --transport stdio --scope project custodes -- uvx custodes mcp
claude mcp add --transport stdio --scope project custodes -- \
  uvx --from git+https://github.com/saliAlavi/custodes custodes mcp

# Custodes in a uv-managed checkout (give the absolute path of your checkout):
claude mcp add --transport stdio --scope project custodes -- \
  uv run --project /absolute/path/to/custodes custodes mcp
```

Or commit the `.mcp.json` yourself:

```json
{
  "mcpServers": {
    "custodes": {
      "type": "stdio",
      "command": "custodes",
      "args": ["mcp"],
      "env": {}
    }
  }
}
```

The `--scope` options:

- `--scope project` shares the server with everyone who uses the project's `.mcp.json`.
- `--scope user` makes it available to you in all your projects.
- Without `--scope`, the default `local` scope keeps it private to you, in the current project.

Claude Code asks for approval before it first uses a project-scoped server; until then
`claude mcp list` shows it as "Pending approval". `claude mcp list`, or `/mcp` inside Claude Code,
shows whether it is connected. If `custodes` is not on Claude Code's `PATH`, put the absolute
path of the console script (for example `<checkout>/.venv/bin/custodes`) in `command`.

The five tools run offline and return structured JSON, and each publishes an output schema.
`audit_tests` takes paths in your project, because tests need their project to run. The other
four take Python source code as strings.

| Tool | Arguments | Returns |
|---|---|---|
| `audit_tests` | `tests`, `target=None`, `min_mks=0.85`, `project_root=None`, `python=None`, `max_mutants=50`, `changed_only=False`, `base=None` | `custodes audit-tests`. The result has `passed`, `failure_reasons`, `next_steps` and `findings`. Each finding has `finding_kind`, `file`, `line`, `test`, a one-sentence `reason`, a `fix`, and a `witness` or `mutant_diff`. Per target function it has the kill score, with up to 5 surviving mutants and their diffs. Paths come back relative to `project_root`. Pass `python` (such as `.venv/bin/python`) when the tests need the project's dependencies. |
| `audit_python_spec` | `source_code`, `fn_name=None`, `min_mks=0.85`, `libraries=None` | Engines 1, 4 and 2. The result has `passed`, `failure_reasons`, `next_steps` (what to fix first) and `load_errors`. Per function it has the vacuity checks, the verification status with any counterexample, the MKS with up to 5 surviving mutants (diff and witness), and all findings. |
| `diff_python_specs` | `source_a`, `source_b`, `fn_name` | Engine 3: `equivalent`, `status`, both query statuses, and each disagreement with its witness. Nothing is executed. |
| `verify_python_impl` | `source_code`, `fn_name=None` | Engine 4 only: `all_verified`, and per function the status, mode and counterexample. It does not check the contract itself, so a vacuous contract verifies trivially. |
| `score_spec_rlvr` | `candidate_source`, `gold_source`, `fn_name` | The [RLVR reward](#rlvr-reward) breakdown. The reference implementation is the gold source's `def`, or the candidate's when the gold's is a stub (`...`, `pass` or `raise NotImplementedError`). |

These cases come back as an MCP tool error (`isError`) with a message:

- source that does not parse;
- a module without any contract;
- an unknown `fn_name`;
- for `audit_tests`: no test file could be read, `changed_only` with `base`, or a git error;
- an unknown argument name (a misspelt `fn_nam` is rejected, not ignored), or an argument of the
  wrong JSON type (`min_mks` must be a number: `true` and `"0.5"` are rejected).

The exception is `score_spec_rlvr`: a candidate that does not parse scores 0.0 with
`SPEC_PARSE_ERROR`.

Arguments are taken as sent: `fn_name` `"null"` names a function called `null`. Error messages
name the argument the problem is in (`source_code:4: invalid Python syntax`). A request whose
JSON the server cannot parse (a lone surrogate escape such as `"\udcff"`, or an integer of more
than 4300 digits), or whose id is neither a string nor an integer (`2.0`, `null`), gets a
JSON-RPC error response with its id (or `null`) instead of no answer.

The server answers one tool call at a time; calls that wait for their turn
do not hold up pings, cancellations or other messages. When the client cancels a call
(`notifications/cancelled`) or disconnects, the call's work stops: its sandbox worker is killed,
its Z3 query is interrupted, the checks of its sampled outputs stop, nothing is reported for it,
and the next call starts right away.
`audit_python_spec`,
`verify_python_impl` and `score_spec_rlvr` run the submitted code in the sandbox (see
[Security](#security)). The sandbox starts in a scratch directory, so the module must be
self-contained; it can import the standard library and `custodes`. `audit_tests` runs your
project's tests with pytest in the project directory, under the same limits. That can take
minutes (`max_mutants` and `changed_only` shorten it).

Two loops work well. For tests, ask the agent to write or change tests, then to call
`audit_tests` with the code they test as `target`. For contracts, ask it to write a function
with contracts, then to call `audit_python_spec` (with `min_mks=1.0` for the strictest gate).
Either way the agent repeats until `passed` is true and `next_steps` is empty.

[Chapter 6 of the manual](docs/MANUAL.md#6-custodes-with-ai-coding-agents) shows the whole
workflow with an agent: project instructions for `CLAUDE.md`, a Claude Code hook that audits
every file Claude edits, and how to catch an agent that changes the contract instead of fixing
the code.

## RLVR reward

`custodes.bench.reward.compute_rlvr_reward` scores a candidate spec against a gold spec and a
reference implementation. It is deterministic and every term comes from a real engine run, so it
can serve as a verifiable reward for reinforcement learning on spec writing.

```python
from custodes.bench.reward import compute_rlvr_reward
from custodes.ir.parser import build_spec, parse_signature

name, params, returns = parse_signature("def withdraw(balance: int, amount: int) -> int")
pre = ["balance >= 0", "amount > 0"]
gold = build_spec(
    name, params, returns,
    requires=pre,
    ensures=[
        "implies(amount <= balance, result == balance - amount)",
        "implies(amount > balance, result == balance)",
    ],
)
reference_impl = """
def withdraw(balance: int, amount: int) -> int:
    if amount <= balance:
        return balance - amount
    return balance
"""

for label, ensures in [
    ("gold", [c.source for c in gold.postconditions]),
    ("weak", ["result >= 0"]),
    ("tautology", ["result >= 0 or result < 0"]),
]:
    candidate = build_spec(name, params, returns, requires=pre, ensures=ensures)
    reward = compute_rlvr_reward(candidate, gold, reference_impl)
    print(f"{label:9} total={reward.total_reward:.3f} gate={reward.gate_failure} "
          f"impl={reward.impl_consistency} mks={reward.mks} pre={reward.pre_equivalent} "
          f"post={reward.post_credit} ({reward.post_relation})")
```

```text
gold      total=1.000 gate=None impl=1.0 mks=1.0 pre=True post=0.3 (equivalent)
weak      total=0.583 gate=None impl=1.0 mks=0.125 pre=True post=0.15 (gold_implies_candidate)
tautology total=0.000 gate=TAUTOLOGICAL_POSTCONDITION impl=0.0 mks=None pre=None post=0.0 (unknown)
```

**The formula** (SPECS.md §7.2):

```text
total = 0                                if the hard validity gate fails
total = 0.20 · impl_consistency          the reference implementation verifies against the candidate
      + 0.30 · m                         the mutation kill score term
      + 0.20 · [preconditions SMT-equivalent to the gold's]
      + 0.30 if the postconditions are equivalent on the shared valid domain,
        0.15 if only a one-way implication is proved, else 0
```

The gate fails on any of these:

- a signature mismatch;
- `VACUOUS_PRECONDITION`, `UNSATISFIABLE_SPEC` or `TAUTOLOGICAL_POSTCONDITION`;
- an undecided hard-gate check;
- a spec the encoder cannot represent.

The sum uses exact rational arithmetic, so a perfect candidate scores exactly 1.0.

A policy is optimised *against* this reward, so the reward is hardened beyond the literal formula
(ADR 0012; the `bench/reward.py` module docstring is the normative text):

- `UNKNOWN` never earns credit.
- `m = killed / (killed + survived + unknown)`, after adjustments:
  - a mutant that Z3 could not classify counts as unknown;
  - a mutant hidden by narrower preconditions counts against the candidate;
  - when the postconditions are not proved equivalent, one more virtual mutant counts against the
    score: a survivor when a disagreement was found, else an unknown.
- Differing `domain_bounds` become precondition clauses, so bounds cannot shrink the comparison
  domain.
- With `float` involved, a Python cross-check can withdraw credit that the Real abstraction
  granted.

As a result, **a candidate scores 0.85 or more only if Z3 proved both its effective preconditions
and its postconditions equivalent to the gold's.**

In the example, `mks` is Engine 2's raw score (1 of 8 mutants killed). The reward's term,
`reward.mks_component`, is `0.3 · 1/9`, because the weak spec also gets the virtual survivor:
`0.20 + 0.033 + 0.20 + 0.15 = 0.583`.

Known limit: a correct candidate that Z3 can prove equivalent only by induction earns no
postcondition credit and scores below 0.70. An example is all-pairs sortedness against a gold
spec that uses adjacent pairs.

To score spec texts against a benchmark task, use `bench.runner.score_candidates`
([example](docs/USAGE.md#scoring-candidates-for-a-benchmark-task)).

## Benchmark

`starter_25` (`src/custodes/bench/datasets/starter_25.jsonl`, loaded as `--suite starter`) has 25
hand-written tasks, 5 per domain: fintech and ledgers, access control, scheduling and allocation,
core algorithms, and data validation. Each task has:

- a natural-language requirement;
- a typed signature;
- a reference implementation;
- an exact gold spec;
- 3 planted traps: one vacuous or tautological spec, one weak spec and one subtly inequivalent
  spec.

8 of the 25 reference implementations are outside the symbolic subset (6 have loops), so the
dynamic mode is exercised too.

```bash
uv run custodes bench                      # score the 25 gold specs
uv run custodes bench --evaluate-traps     # also score the 75 traps
# A suite given as a file, scored in this process, as JSON:
uv run custodes bench --suite src/custodes/bench/datasets/starter_25.jsonl --jobs 1 --format json
```

`--suite regression` is a small offline corpus for CI. It has 2 spec tasks, with vacuous,
tautological, weak and inequivalent traps, and 5 *test-suite tasks*. Each test-suite task is a
module and its tests, with planted flaws: none, no assertion, a tautological assertion, a mock
in place of the tested code, or one loose comparison. `audit-tests` must report each planted
flaw, and the good suite must pass. CI runs it on every push and keeps the report:

```bash
SOURCE_DATE_EPOCH=0 uv run custodes bench --suite regression --evaluate-traps \
  --report-md bench-report.md
```

`--evaluate-traps` is a deterministic, offline self-test of the reward and the engines. It passes
only if:

- every gold spec scores exactly 1.0: the reference implementation verifies, no mutant survives
  or stays unknown, and the gate is decided within the default timeout;
- every vacuous or tautological trap scores exactly 0.0, caught by the hard gate;
- every weak or inequivalent trap scores strictly below 0.85.

On the development host (a shared, loaded machine) it reported 25/25 gold specs at 1.0 and 75/75
traps caught. That run took 87.6 s of wall time and about 236 s of CPU, with 4 jobs (the default
there: the usable CPUs, at most 4). It shows that the reward separates these 100 specs as
intended. It is not a measure of how well Custodes does on specs outside the suite.

`bench --model NAME [--samples N]` scores LLM-generated candidates instead (the `[llm]` extra).
That mode and custom suites are described in
[`docs/USAGE.md`](docs/USAGE.md#llm-candidates-and-custom-suites).

## Python API

The CLI, the MCP server and the benchmark all go through `custodes.api`: `audit_paths`,
`audit_source`, `audit_tests`, `diff_paths`, `diff_sources`, `verify_source`, `score_sources` and
`disambiguate`,
configured with `custodes.config.AuditConfig`. A runnable example and the table of `AuditConfig`
parameters are in [`docs/USAGE.md`](docs/USAGE.md#python-api); the module APIs and exact
semantics are in [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## Security

**The sandbox is not a security boundary.** Engines 2 and 4 run your implementation and its
mutants in a separate worker process. The worker has:

- a per-call timeout;
- an overall wall-clock limit;
- address-space and CPU limits (Linux; CPU only on macOS; neither on Windows, see
  [Install](#install));
- no core dumps.

When it ends, processes it left behind are killed: its process group, plus on Linux the ones that
left it (best effort); on Windows, its job object. It has **no filesystem or network isolation**
(ADR 0005). Audit only code you would run in your own tests, and do not run
Custodes on untrusted code. That includes the MCP tools, which run whatever source the agent
sends, and `audit_tests`, which runs the tests at the paths the agent names.

`custodes audit-tests --target` runs your test suite with pytest, once per mutant, in processes
with the same platform's limits but with your permissions and full filesystem and network
access, as `pytest` itself would have. Without `--target`, it only reads the tests with `ast` and
Z3. It never writes to your files: mutants are served from memory.

Loading a spec never executes it. Python files are read with `ast` and SMT-LIB2 files with an
s-expression reader, and Custodes' source contains no `eval` or `exec`. Implementations and
mutants run only inside the sandbox worker, which writes the module text to a scratch file and
imports it with `importlib` (`spec_from_file_location` and `exec_module`) as a module named
`__custodes_target__`. A module inside a package is imported as `python -m pkg.mod` would import
it, so relative imports work; its own directory is on `sys.path` too, and is the working
directory. User code sees `sys.stdin`, `sys.stdout` and `sys.stderr` as real streams on
`/dev/null`.

## Determinism

- Z3 runs with a pinned seed (`audit --seed`, default 42), and every query has a timeout
  (`--timeout-ms`, default 5000 ms). The same seed drives the input samplers: their random source
  is a `random.Random` seeded from it alone, so the sampled inputs do not depend on anything else
  in the process (such as other imported modules), and sampling writes no files. The sandbox
  worker sets `PYTHONHASHSEED=0` and calls `random.seed(0)` before it loads each module.
- Each query runs in a fresh `z3.Context` (ADR 0007). Witness minimisation is limited by a Z3
  resource budget, not by the clock, so witnesses do not depend on machine load (ADR 0011).
- Mutants and samples are generated in a fixed order, and reports carry no timestamps. Two runs
  over the same input give identical JSON except for the `elapsed_ms` fields.
- Caveat (ADR 0010, ADR 0019): within one process, earlier work was observed to change whether a
  *quantified* query comes back `UNKNOWN`, and which genuine witness is shown. The cause found
  was that SMT-LIB files parsed earlier left their definitions in Z3's main context, and every
  later query carried them; Custodes now parses in a private context. Verdicts were never
  affected, and reports are identical across fresh processes. `bench --jobs N` still runs each
  task in a fresh interpreter, as a precaution.
- Z3's timeout is not a hard wall clock: rare nonlinear real queries can overrun it. The sandbox's
  per-call limits are wall-clock limits, so a slow function can time out on a heavily loaded
  machine. A timeout is never counted as a pass.
- LLM sampling (`disambiguate`, `bench --model`) is not deterministic.

## Development

In a checkout of the source (see [Install](#install)):

```bash
uv sync --all-extras                  # all extras and the dev tools
uv run pytest -q                      # the full suite: real Z3 and real subprocesses
uv run pytest -q --cov=custodes       # with coverage
uv run pytest tests/test_vacuity.py   # one area
uv run pytest -m "not slow"           # skip the end-to-end benchmark tests
uv run mypy src/custodes              # mypy --strict (configured in pyproject.toml)
uv run ruff check src tests
uv run ruff format --check src tests
```

The full suite takes about 8 minutes on an idle machine and much longer on a loaded one. Tests use
real Z3 and real subprocess execution; only the LLM provider is faked. They are deterministic,
with fixed seeds and Hypothesis `derandomize=True`. A test that pins a Z3 search path, or needs a
Z3 main context that nothing has parsed in, carries `@pytest.mark.fresh_process` and runs in its
own interpreter (`tests/conftest.py`). Timing assertions use CPU time, never wall-clock time.

Project rules are in [`CLAUDE.md`](CLAUDE.md). The documents:

| Document | Contents |
|---|---|
| [`docs/MANUAL.md`](docs/MANUAL.md) | The guide; start there. Why Custodes exists, a quick start, each problem it catches with a runnable example, use with AI coding agents such as Claude Code, CI, runtime checks, the Python API, SMT-LIB2, RLVR, reading a report, limits and common problems. |
| [`docs/REFERENCE.md`](docs/REFERENCE.md) | Every option, status, finding kind, rule and limit, and the detailed version of each use case. |
| [`docs/examples/`](docs/examples/) | Every file the manual shows. |
| [`SPECS.md`](SPECS.md) | The product specification. |
| [`docs/USAGE.md`](docs/USAGE.md) | Runtime checks, the Python API and `AuditConfig`, scoring benchmark candidates, custom suites. |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | The engineering contract: layers, module APIs, exact semantics. |
| [`docs/adr/`](docs/adr/) | Architecture decision records, including every deliberate deviation from `SPECS.md`. |
| [`docs/IMPLEMENTATION_LOG.md`](docs/IMPLEMENTATION_LOG.md) | The ledger of implemented features, tests and phase gates. |
| [`CHANGELOG.md`](CHANGELOG.md) | User-visible changes per version. |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | How to set up, test and submit a change, and how a release is made. |
| [`SECURITY.md`](SECURITY.md) | How to report a vulnerability, and what the sandbox does and does not protect against. |

Where the code deliberately differs from the literal `SPECS.md` text (each with its ADR):

- Engine 1 has the extra `PARTIAL_CLAUSE` check (ADR 0002).
- The CI gate also fails on undecided hard-gate checks and on undecided mutants (ADR 0009,
  ADR 0011).
- The RLVR reward is hardened (ADR 0012).
- The `[llm]` floors are `anthropic>=2.20.0` and `openai>=3.66.0`, and the default model is
  `claude-opus-5-5` (ADR 0013).

## Contributing

Bug reports, ideas and pull requests are welcome. [`CONTRIBUTING.md`](CONTRIBUTING.md) describes
the workflow and the project's rules. A wrong verdict, for example a vacuous spec that passes, is
the most serious kind of bug. Report security problems privately, as [`SECURITY.md`](SECURITY.md)
describes. Everyone taking part follows the [code of conduct](CODE_OF_CONDUCT.md).

## Citation

If you use Custodes in your research, please cite it. GitHub's "Cite this repository" button
reads [`CITATION.cff`](CITATION.cff); in BibTeX:

```bibtex
@software{alavi_custodes_2026,
  author  = {Alavi, Ali},
  title   = {Custodes: the verifier for the verifier},
  year    = {2026},
  version = {0.1.0},
  license = {Apache-2.0},
  url     = {https://github.com/saliAlavi/custodes}
}
```

## License

Copyright 2026 Ali Alavi. Custodes is licensed under the [Apache License 2.0](LICENSE). You may
use, copy, change and redistribute it, also commercially. When you redistribute it, include the
license and the [`NOTICE`](NOTICE) file, keep the copyright notices, and mark the files you
changed. Each contributor also gives you a license to their patents that cover their
contribution; your patent license ends if you sue anyone claiming that Custodes infringes a
patent. The license gives no right to use the project's name as a trademark, and it comes with no
warranty. This is a summary; the terms are in [`LICENSE`](LICENSE).

Two files are third-party work and keep their own terms:
[`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md), adapted from the Contributor Covenant (CC BY-SA 4.0),
and the OASIS SARIF 2.1.0 schema vendored in [`tests/fixtures/sarif/`](tests/fixtures/sarif/)
(Copyright © OASIS Open).
