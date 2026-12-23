# Custodes reference

This is the complete reference for Custodes 0.1.0: every concept, option, status, finding kind,
rule and limit, with the detailed version of each use case. **New to Custodes? Start with the
[manual](MANUAL.md)**, which explains what Custodes is for and walks through each feature with
small examples. Come here when you need the exact rules.

**Conventions used in this reference**

- Commands are written as `custodes ...` and `python ...`. They assume that `custodes` is on your
  `PATH` and that `python` can import it: installed from PyPI into the active environment, or
  the activated virtual environment of a checkout (see [Install](#31-install)). If you use uv in
  a checkout without activating the environment, put `uv run` in front of each command, or
  `uv run --project /path/to/custodes` when you are somewhere else. Commands that use the
  `examples/` files run in the root of a checkout.
- Every output shown was produced by running the command shown, on Linux with Python 3.11 and
  Z3 5.5.0. Long outputs are cut where a line shows `...`; nothing else was changed, except that
  spaces at the ends of lines were removed. Timing columns (`ms`, `Wall time`) differ from run
  to run and from machine to machine.
- When its output is not a terminal, Custodes formats its text for 80 columns. In a terminal it
  uses the width of the terminal, so line breaks can differ from the examples.
- `$ echo $?` shows the exit code of the command before it.

## Contents

1. [Examples of the three spec failures](#1-examples-of-the-three-spec-failures)
2. [Core concepts](#2-core-concepts)
3. [Install, the tutorials and the shipped examples](#3-install-the-tutorials-and-the-shipped-examples)
4. [Use cases in detail](#4-use-cases-in-detail)
5. [Writing good contracts](#5-writing-good-contracts)
6. [Reading a report](#6-reading-a-report)
7. [Command and configuration reference](#7-command-and-configuration-reference)
8. [Limits: when not to trust a result](#8-limits-when-not-to-trust-a-result)
9. [Troubleshooting and FAQ](#9-troubleshooting-and-faq)
10. [Other documents](#10-other-documents)

---

## 1. Examples of the three spec failures

Three short examples of the failures Custodes looks for, with the output it gives. The
[manual](MANUAL.md) explains each one step by step.

### 1.1 Vacuous specs

A *vacuous* spec checks nothing. Either no input is allowed (the preconditions can never hold),
or every result is allowed (the postconditions always hold).

Here an author meant "a percentage between 0 and 100" but wrote a range that no integer is in:

```python
from custodes import ensures, requires

@requires("price >= 0")
@requires("0 < percent < 1")
@ensures("result == price - price * percent // 100")
def discounted(price: int, percent: int) -> int:
    return price - price * percent // 100
```

An implementation check alone is satisfied. Engine 4 of Custodes (its implementation checker,
see [2.3](#23-the-four-engines)), called on its own through the MCP tool `verify_python_impl`,
reports a proof:

```json
{
  "all_verified": true,
  "functions": [
    {
      "function": "discounted",
      "status": "verified_proven",
      ...
```

That proof is true and useless: with no valid input, every implementation is "correct". (Its only
finding is a `PROOF_UNCHECKED` note: Engine 4 could not run the code to cross-check the proof,
because no input is valid.) The full audit catches it:

```console
$ custodes audit discount.py
...
Engine 1 checks
    check                  status    ms   clause
    ────────────────────────────────────────────
    vacuous_precondition   UNSAT    1.8
    Engine 1 stopped after a hard-gate finding; the remaining checks did not
    run.
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: no, the implementation could not be run (see PROOF_UNCHECKED)
Mutation analysis: not run

Findings (1 critical, 0 warning, 1 info)
    CRITICAL (1)
        CRITICAL  VACUOUS_PRECONDITION  in `discounted`
            No input satisfies the preconditions: `0 < percent < 1` (line 5) is
            unsatisfiable on its own. Every implementation satisfies this spec
            vacuously; the remaining checks were skipped.
            clause: `0 < percent < 1`
            location: discount.py:5
    INFO (1)
        INFO  PROOF_UNCHECKED  in `discounted`
            Z3's proof that `discounted` satisfies its contract could not be
            cross-checked by running the implementation: no valid inputs found:
            sampling found no input that satisfies the preconditions and domain
            bounds. The verdict rests on the symbolic proof alone.
            location: discount.py:7

Verdict: FAILED
...
$ echo $?
1
```

The other kind of vacuous spec is a postcondition that is always true. A common form restates
the precondition instead of saying anything about the result:

```python
from custodes import ensures, requires

@requires("len(xs) > 0")
@ensures("len(xs) > 0")
def largest(xs: list[int]) -> int:
    best = xs[0]
    for x in xs:
        if x > best:
            best = x
    return best
```

```console
$ custodes audit largest.py
...
Findings (1 critical, 1 warning, 1 info)
    CRITICAL (1)
        CRITICAL  TAUTOLOGICAL_POSTCONDITION  in `largest`
            Any return value satisfies the spec: for every valid input the
            postcondition `len(xs) > 0` (line 5) holds whatever the function
            returns (it follows from the preconditions alone), so the spec
            checks nothing about the result.
...
```

### 1.2 Weak specs

A *weak* spec is not empty, but it accepts wrong implementations. This contract looks
reasonable:

```python
from custodes import ensures, requires

@requires("price >= 0")
@requires("0 <= percent <= 100")
@ensures("result >= 0")
@ensures("result <= price")
def apply_discount(price: int, percent: int) -> int:
    """Price after a percentage discount, rounded down to whole cents."""
    return price - price * percent // 100
```

The implementation satisfies it, and Z3 proves that. But `return 0` would satisfy it too, and so
would `return price` (no discount at all). Custodes finds this by *mutation testing*: it makes
small changes to the code (*mutants*) and checks whether the spec rejects each changed version.

```console
$ custodes audit pricing.py
...
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: running it on 50 sampled valid inputs agrees with the proof
Mutation analysis (symbolic): MKS 0.38 (3/8) is below the threshold 0.85
    8 candidates, 8 evaluated: 3 killed, 5 survived, 0 equivalent, 0 undecided,
    0 unknown
    Surviving mutants (5)
        M001 [return, symbolic] line 10: `return price - price * percent // 100`
        -> `return 0`
            ...
            witness: price=1, percent=0 -> reference=1, mutant=0
...
Verdict: FAILED
    - `apply_discount`: mutation kill score 0.38 is below the minimum 0.85
```

The witness line reads: for `price=1, percent=0` the real code returns 1, the mutant returns 0,
and the contract accepts both. [Use case 4.1](#41-review-contracts-written-by-an-ai-agent)
continues this example, and shows that a precise contract also finds a real bug in this code.

### 1.3 Intent drift

Two specs written for the same English requirement often disagree on edge cases. Take the
requirement "shipping is free for orders of 50 or more; otherwise it costs 7". Two people (or two
model samples) write:

```python
# shipping_a.py
@requires("total >= 0")
@ensures("implies(total >= 50, result == 0)")
@ensures("implies(total < 50, result == 7)")

# shipping_b.py
@requires("total > 0")
@ensures("implies(total > 50, result == 0)")
@ensures("implies(total <= 50, result == 7)")
```

Both look right. `custodes diff` finds the exact inputs where they differ (the full files are
in [use case 4.4](#44-detect-intent-drift-between-two-specs)):

```console
$ custodes diff shipping_a.py shipping_b.py
Spec diff: spec A `shipping` vs spec B `shipping` ──────────────────────────────
Verdict: INEQUIVALENT
Queries
    query           status   meaning
    ───────────────────────────────────────────
    precondition    SAT      disagreement found
    postcondition   SAT      disagreement found
Precondition disagreement
    input: total=0
    spec A (`shipping`): ACCEPTS
    spec B (`shipping`): REJECTS
Postcondition disagreement
    input: total=50
    output: result=0
    spec A (`shipping`): ALLOWS
    spec B (`shipping`): FORBIDS
...
```

An order of exactly 50 ships free under spec A and costs 7 under spec B. The requirement says
"50 or more", so spec B is wrong on that edge.

## 2. Core concepts

How Custodes works, in short:

- **Proofs where possible.** Specs and loop-free code are translated to Z3 formulas. A vacuous
  precondition, a tautology, a correct implementation or an equivalence is *proved*, not
  guessed from tests. A proof that an implementation is correct is also cross-checked by
  running the code, and when Python disagrees, Python wins.
- **Mutation testing to measure strength.** The *mutation kill score* (MKS) is the share of
  behaviour-changing mutants that the spec rejects. Each surviving mutant comes with a concrete
  input on which a wrong program passes.
- **Differential equivalence.** Two specs are compared with Z3; any difference comes with a
  witness input (and output).
- **Deterministic and offline by default.** Z3 runs with a fixed seed, inputs are sampled from a
  seeded generator, and the same input gives the same report. No network and no API key are
  needed, except for the two LLM features.
- **Honest about what it does not know.** Z3 can answer *unknown* (for example after a timeout).
  Custodes reports this as `UNKNOWN` and never counts it as a pass. When a result rests on
  sampling instead of a proof, or on an abstraction (floats as real numbers), the report says
  so.

This section defines the words the rest of this reference uses.

### 2.1 Contracts

A **contract** (or spec) is a set of **clauses**. Each clause is a Python expression in a string.

| Clause | Written as | Meaning |
|---|---|---|
| Precondition | `@requires("expr")` | What a caller must guarantee. It can use the parameters. |
| Postcondition | `@ensures("expr")` | What the function must guarantee. It can use the parameters and `result`, the return value. |
| Invariant | `@invariant("expr")` | Treated exactly like a postcondition (ADR 0003). Finding messages call it "the invariant" (`details.clause_kind` is `invariant`); the contract listing and the JSON list it with the postconditions. |
| Metadata | `@spec_meta(nondeterministic=..., domain_bounds=...)` | Optional settings, see below. Keyword arguments only. |

**Domain bounds.** `@spec_meta(domain_bounds={"n": (0, 100)})` limits an `int` parameter to an
inclusive range. Unlike a precondition, the bounds limit *every* question Custodes asks about the
spec. They also steer the input sampler.

**Nondeterministic.** `@spec_meta(nondeterministic=True)` says that several results are correct
for one input. It turns off the `UNDERSPECIFIED_OUTPUT` check.

A **valid input** is an input that is inside the domain bounds and satisfies every precondition.

**A clause holds if and only if it can be evaluated without an error and is true.** `xs[0] > 0`
does not hold for an empty list, and `a // b == q` does not hold when `b == 0`. So a precondition
that would raise rejects the input, and a postcondition that would raise rejects the output
(ADR 0002).

The **implementation** is the body of the function under the decorators. An SMT-LIB2 spec has
no implementation.

### 2.2 Z3 answers and witnesses

Every question Custodes asks Z3 has one of three answers:

- **SAT**: Z3 found an example (a *model*). Custodes turns it into a **witness**: concrete
  input values, and often output values, that show the answer.
- **UNSAT**: Z3 proved that no example exists.
- **UNKNOWN**: Z3 could not decide, for example because of the time limit (default 5000 ms per
  query) or because a formula with quantifiers is too hard. UNKNOWN is never a pass.

Witnesses from Z3 are *replayed*: Custodes evaluates them again with Python semantics. If the
replay disagrees, the report adds `WITNESS_REPLAY_MISMATCH`.

### 2.3 The four engines

| Engine | Question it answers | How | Main output |
|---|---|---|---|
| 1. Vacuity | Is the spec meaningful? Is it consistent? Is any clause redundant? Does it fix one result per input? Can a clause raise? | Z3 queries on the spec alone | Six checks and their findings |
| 2. Mutation | Is the spec strong enough to reject wrong code? | Mutants of the implementation, classified with Z3 or by running them | MKS, surviving mutants with witnesses |
| 3. Equivalence | Do two specs mean the same? | Two Z3 queries (preconditions, postconditions) | `EQUIVALENT`, `INEQUIVALENT` or `UNKNOWN`, with witnesses |
| 4. Verifier | Does the implementation satisfy its spec? | A Z3 proof for loop-free code, cross-checked by running the code on up to 50 sampled valid inputs; otherwise runs on sampled valid inputs | A verification status and a counterexample |

`custodes audit` runs Engine 1, then Engine 4, then Engine 2 on every function with a contract.
Engine 2 does not run after a CRITICAL Engine 1 finding. `custodes diff` runs Engine 3.

**Symbolic and dynamic mode.** Engines 2 and 4 work in *symbolic* mode when the function body
can be translated to Z3: loop-free code made of assignments, `if`/`elif`/`else`, `return`,
`raise` and `assert`, using parameters, locals and the supported builtins. Otherwise they work in
*dynamic* mode: they run the code in a separate worker process (the *sandbox*) on sampled valid
inputs (200 by default). Dynamic results are evidence, not proofs.

**The cross-check of a proof.** When Z3 proves an implementation correct, Engine 4 still runs
it in the sandbox on up to 50 sampled valid inputs (fewer when `--samples` is smaller, or when
fewer valid inputs exist). Python is the reference: a sample that breaks the contract turns the
proof into `VIOLATED` (in dynamic mode), with a `PROOF_CONTRADICTED` warning that says why the
proof was wrong, usually the float abstraction ([section 8](#8-limits-when-not-to-trust-a-result)).
When no sample could run, the proof stands with a `PROOF_UNCHECKED` note, and the gate can still
pass. That includes a module that does not load in the sandbox: with `import nosuchmodule_xyz`
at the top, a proved `inc` passes, and the note says `the implementation could not be loaded in
the sandbox: import failed: ModuleNotFoundError: No module named 'nosuchmodule_xyz'`. Read
`PROOF_UNCHECKED` notes.

### 2.4 Verdicts

**Implementation status** (Engine 4; the terminal shows the upper-case form, JSON the lower-case
form):

| Status | Meaning |
|---|---|
| `VERIFIED_PROVEN` | Z3 proved that the implementation satisfies the contract for every valid input, and running it on the cross-check samples agreed (or no sample could run, which a `PROOF_UNCHECKED` note says). |
| `VERIFIED_BOUNDED` | The implementation satisfied the contract on every sampled valid input. Not a proof. |
| `VIOLATED` | A valid input exists on which the implementation raises, returns a value of the wrong type, or returns a value that breaks a postcondition. In dynamic mode a call that does not finish within the per-call time limit (2 s by default) also counts as a violation. The counterexample shows it. A run that contradicts a Z3 proof also gives `VIOLATED`. |
| `UNKNOWN` | No decision: Z3 was undecided and no sample was conclusive, or the module could not be loaded. |
| `NOT_APPLICABLE` | There is no implementation (SMT-LIB2 specs). |

**Mutant status** (Engine 2):

| Status | Meaning | Counted in MKS? |
|---|---|---|
| `killed` | The contract rejects the mutant on some valid input. | yes |
| `survived` | On some valid input the mutant behaves differently from the original, and the contract accepts the mutant's result. | yes |
| `equivalent` | Z3 proved that the mutant behaves like the original on every valid input. | no |
| `undecided_or_equivalent` | Dynamic mode: no sample showed a difference. Maybe equivalent, not proved. | no |
| `unknown` | Could not be classified (for example Z3 timed out and no sample was conclusive). | only in the lower bound |

**Equivalence status** (Engine 3): `EQUIVALENT` (both disagreement queries are UNSAT),
`INEQUIVALENT` (a witness was found), `UNKNOWN` (not decided). In a disagreement, each spec
**ACCEPTS** or **REJECTS** an input, and **ALLOWS** or **FORBIDS** an output.

### 2.5 Findings and severities

A **finding** is one issue or notice about one function. Every finding has a *kind* (for example
`WEAK_SPEC`) and a *severity*:

- **CRITICAL**: a defect. Every CRITICAL finding fails the CI gate.
- **HIGH**: (`custodes audit-tests` only) a test that cannot do its job, for example one that
  swallows every error. It fails the `audit-tests` gate unless `--fail-on critical` is given
  (except `WEAK_TEST_SUITE`, which follows the `--min-mks` rule whatever `--fail-on` is).
- **WARNING**: a problem to look at. Warnings alone do not fail the gate (but see `WEAK_SPEC`
  and the gate rules below).
- **INFO**: a notice about how a result was obtained, for example "this was sampled, not
  proved".

Section [6.4](#64-every-finding-kind) lists all 25 kinds.

### 2.6 The mutation kill score

```text
MKS             = killed / (killed + survived)
MKS lower bound = killed / (killed + survived + unknown)
```

Equivalent and undecided mutants are not counted. The lower bound is the score you would get if
every unclassified mutant survived. When no mutant behaves differently from the original, the MKS
is undefined (`null` in JSON). The default threshold is 0.85 (`--min-mks`).

### 2.7 The CI gate and exit codes

The **CI gate** is the pass/fail verdict of `custodes audit`. The report lists every reason it
fails (`failure_reasons`); it passes (`passed: true`) when there is none. The gate fails on:

1. any CRITICAL finding, including a file or function that could not be loaded and a contract
   that Custodes does not audit (for example on a method, see [5.2](#52-what-custodes-reads));
2. a hard-gate Engine 1 check (vacuous precondition, unsatisfiable spec, tautological
   postcondition) that Z3 could not decide;
3. an implementation that is not verified (`VIOLATED` or `UNKNOWN`; `NOT_APPLICABLE` is exempt);
4. an MKS below the minimum;
5. unknown mutants that could bring the score below the minimum (the lower bound is below it).

Every command uses the same **exit codes**:

| Code | Meaning |
|---|---|
| `0` | Passed: the audit gate passed, the specs are proved equivalent, the candidates agree, or the benchmark passed (with `bench --model`: every task was scored). |
| `1` | The check ran and failed: the gate failed, the specs are not proved equivalent, the candidates disagree, a trap was missed. |
| `2` | Usage, load or internal error: bad options, nothing could be loaded, the LLM is not available, a `bench --model` task could not be scored, the output could not be written, or a bug. |

Exit code 1 never means a crash. It means "the gate failed", not "there are findings".
`REDUNDANT_CLAUSE`, `UNDERSPECIFIED_OUTPUT`, `PARTIAL_CLAUSE` and INFO notes alone give exit
code 0. Besides any CRITICAL finding, the gate fails on two WARNING findings, `WEAK_SPEC` (the
kill score is below the minimum) and `IMPL_UNVERIFIED` (the implementation check was
undecided), when a hard-gate check is undecided, and when undecided mutants could bring the
kill score below the minimum.

## 3. Install, the tutorials and the shipped examples

### 3.1 Install

You need Python 3.11 or later, on Linux, macOS or Windows. The full test suite runs on Linux with
Python 3.11 to 3.15; CI also runs the portable tests and the commands on macOS and Windows. The
checks that only read code work the same on every platform. Code that Custodes runs is isolated
in the platform's [sandbox mode](#81-sandbox-modes-by-platform): `linux-rlimit` on Linux,
`posix-basic` on macOS, `subprocess-timeout` on Windows.

**Custodes is not on PyPI yet.** Until its first release is published, install it from GitHub;
every command in this reference then works the same:

```bash
pip install git+https://github.com/saliAlavi/custodes
uv tool install git+https://github.com/saliAlavi/custodes   # or: a stand-alone command
```

**From PyPI** (once published), into a virtual environment or as a stand-alone tool:

```bash
pip install custodes              # core: works offline, no API key
pip install 'custodes[llm]'       # optional: adds the [llm] extra
uv tool install custodes          # or: a stand-alone `custodes` command, with uv
pipx install custodes             # or: the same, with pipx
uvx custodes --version            # or: run it once without installing
```

`python` can import `custodes` (for the [Python API](#49-the-python-api-in-your-own-tooling)
and for runtime checks) only in an environment where it is installed with pip. A tool installed
with `uv tool` or `pipx` gives you the `custodes` command alone.

**From source**, to run the `examples/` files, to follow the parts of this reference that use them,
or to work on Custodes. With [uv](https://docs.astral.sh/uv/), the project's own tool:

```bash
git clone https://github.com/saliAlavi/custodes.git
cd custodes
uv sync                       # creates .venv with Custodes, Z3 and the dev tools
uv sync --extra llm           # optional: also installs the [llm] extra
source .venv/bin/activate     # puts `custodes` on your PATH
custodes --version
```

With pip, inside a virtual environment in the checkout:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e .              # core: works offline, no API key
pip install -e '.[llm]'       # optional: adds the [llm] extra
custodes --version
```

Every way prints:

```console
$ custodes --version
custodes 0.1.0
```

The **`[llm]` extra** installs `anthropic>=2.20.0` and `openai>=3.66.0`. Only
`custodes disambiguate` and `custodes bench --model` need it, and they also need an API key.
Everything else works without it and without network access: `audit`, `diff`, `bench`, the MCP
server and the Python API.

### 3.2 Tutorial: from a weak contract to a strong one

This tutorial takes about five minutes. You audit a good contract, then a weak one, and then you
make the weak one strong by following the surviving mutants that Custodes reports.

**Step 1: audit a good contract.** From the root of the checkout, audit the example from the
product spec, [`examples/withdraw.py`](../examples/withdraw.py):

```python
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
$ custodes audit examples/withdraw.py
Custodes 0.1.0: 1 function audited in 1 file
files: examples/withdraw.py

withdraw  examples/withdraw.py:18 ──────────────────────────────────────────────
Contract
    requires balance >= 0
    requires amount > 0
    ensures  result >= 0
    ensures  implies(amount <= balance, result == balance - amount)
    ensures  implies(amount > balance, result == balance)
Engine 1 checks
    check                        status    ms   clause
    ────────────────────────────────────────────────────────────────────────────
    vacuous_precondition         SAT      1.6
    unsatisfiable_spec           SAT      1.8
    tautological_postcondition   SAT      1.4
    redundant_precondition[0]    SAT      1.0   balance >= 0
    redundant_precondition[1]    SAT      0.9   amount > 0
    redundant_postcondition[0]   UNSAT    1.3   result >= 0
    redundant_postcondition[1]   SAT      1.3   implies(amount <= balance,
                                                result == balance - amount)
    redundant_postcondition[2]   SAT      1.2   implies(amount > balance, result
                                                == balance)
    underspecified_output        UNSAT    1.4
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: running it on 50 sampled valid inputs agrees with the proof
Mutation analysis (symbolic): MKS 1.00 (8/8) meets the threshold 0.85
    8 candidates, 8 evaluated: 8 killed, 0 survived, 0 equivalent, 0 undecided,
    0 unknown

Findings (0 critical, 1 warning, 0 info)
    WARNING (1)
        WARNING  REDUNDANT_CLAUSE  in `withdraw`
            The postcondition `result >= 0` (line 15) is redundant: given the
            preconditions it is implied by the other postconditions, so removing
            it does not change which return values are allowed.
            clause: `result >= 0`
            location: examples/withdraw.py:15

Verdict: PASSED
$ echo $?
0
```

Read it from the top. Engine 1 found inputs that satisfy the preconditions (`SAT` on
`vacuous_precondition` is good), and found that the postconditions do restrict the result (`SAT`
on `tautological_postcondition` is good). Engine 4 proved the implementation correct for all
inputs, and running it on 50 sampled valid inputs agreed with the proof (`cross-checked`).
Engine 2 made 8 mutants and the contract rejects all of them. The one warning is true:
`result >= 0` follows from the other two postconditions.

**Step 2: audit a weak contract.** Work in a new, empty directory for your own files. Create
`fee.py`. The function computes a payment fee in cents: premium customers pay nothing, payments
under 100 cents pay a flat 5, larger payments pay 5% rounded down. The first contract only says
that the fee is not negative:

```python
from custodes import ensures, requires

@requires("amount >= 0")
@ensures("result >= 0")
def fee(amount: int, premium: bool) -> int:
    """The fee for a payment of `amount` cents."""
    if premium:
        return 0
    if amount < 100:
        return 5
    return amount // 20
```

```console
$ custodes audit fee.py
Custodes 0.1.0: 1 function audited in 1 file
files: fee.py

fee  fee.py:6 ──────────────────────────────────────────────────────────────────
Contract
    requires amount >= 0
    ensures  result >= 0
Engine 1 checks
    check                        status    ms   clause
    ──────────────────────────────────────────────────
    vacuous_precondition         SAT      1.8
    unsatisfiable_spec           SAT      1.0
    tautological_postcondition   SAT      1.0
    underspecified_output        SAT      1.6
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: running it on 50 sampled valid inputs agrees with the proof
Mutation analysis (symbolic): MKS 0.10 (2/20) is below the threshold 0.85
    22 candidates, 22 evaluated: 2 killed, 18 survived, 2 equivalent, 0
    undecided, 0 unknown
    Surviving mutants (5 of 18)
        M001 [branch, symbolic] line 8: `if premium` -> `if True`
            --- original
            +++ mutant
            @@ -4,3 +4,3 @@
                 """The fee for a payment of `amount` cents."""
            -    if premium:
            +    if True:
                     return 0
            witness: amount=0, premium=False -> reference=5, mutant=0
        M002 [branch, symbolic] line 8: `if premium` -> `if False`
            ...
            witness: amount=0, premium=True -> reference=0, mutant=5
        M003 [return, symbolic] line 9: `return 0` -> `return 0 + 1`
            ...
            witness: amount=0, premium=True -> reference=0, mutant=1
        M004 [constant, symbolic] line 9: `return 0` -> `return 1`
            ...
            witness: amount=0, premium=True -> reference=0, mutant=1
        M006 [branch, symbolic] line 10: `if amount < 100` -> `if True`
            ...
            witness: amount=120, premium=False -> reference=6, mutant=5
        ... and 13 more (see the JSON report)

Findings (0 critical, 2 warning, 0 info)
    WARNING (2)
        WARNING  UNDERSPECIFIED_OUTPUT  in `fee`
            The postconditions allow more than one return value: for amount=0,
            premium=False both result=1 and result=0 satisfy every
            postcondition. If one exact result is intended, strengthen the
            postconditions; if several are, mark the function
            @spec_meta(nondeterministic=True).
            location: fee.py:6
            witness: amount=0, premium=False -> r1=1, r2=0
        WARNING  WEAK_SPEC  in `fee`
            The contract of `fee` is weak: mutation kill score 0.10 (2/20) is
            below the threshold 0.85. It kills 2 of the 20 behaviourally
            distinct mutants and 18 survive: each survivor is a wrong
            implementation the contract accepts (2 equivalent, 0 undecided and 0
            unknown mutants are not counted). For example, line 8: `if premium`
            -> `if True` survives. Strengthen the postconditions so that they
            reject the survivors.
            ...

Verdict: FAILED
    - `fee`: mutation kill score 0.10 is below the minimum 0.85
$ echo $?
1
```

The implementation is proved correct, but 18 of 20 wrong versions pass too. Two mutants are
`equivalent`: changing `amount < 100` to `amount <= 100` or to `amount < 101` changes nothing,
because `100 // 20` is 5 as well. Custodes proved this and does not count them.

To see all 18 survivors, run `custodes audit fee.py --format json` and look at
`functions[0].mutation.mutants`. By the lines they change, they fall into three groups, one per
branch of the code: the premium test and its `return 0` (M001 to M004), the small-payment test
and its `return 5` (the survivors among M006 to M016), and the 5% `return` (M017 to M021). Each
group needs a clause.

**Step 3: pin down the premium branch.** The witnesses of M002 to M004 say: for a premium
customer, the code returns 0 but the contract also accepts 1 and 5. Add one clause:

```python
@requires("amount >= 0")
@ensures("result >= 0")
@ensures("implies(premium, result == 0)")
```

```console
$ custodes audit fee.py
...
Mutation analysis (symbolic): MKS 0.25 (5/20) is below the threshold 0.85
    22 candidates, 22 evaluated: 5 killed, 15 survived, 2 equivalent, 0
    undecided, 0 unknown
    Surviving mutants (5 of 15)
        M001 [branch, symbolic] line 9: `if premium` -> `if True`
            ...
            witness: amount=0, premium=False -> reference=5, mutant=0
        M006 [branch, symbolic] line 11: `if amount < 100` -> `if True`
            ...
            witness: amount=120, premium=False -> reference=6, mutant=5
...
```

**Step 4: pin down small payments.** The witness of M001 is now a small payment by a normal
customer: the code returns 5, the mutant 0. Add:

```python
@requires("amount >= 0")
@ensures("result >= 0")
@ensures("implies(premium, result == 0)")
@ensures("implies(not premium and amount < 100, result == 5)")
```

```console
$ custodes audit fee.py
...
Mutation analysis (symbolic): MKS 0.60 (12/20) is below the threshold 0.85
    22 candidates, 22 evaluated: 12 killed, 8 survived, 2 equivalent, 0
    undecided, 0 unknown
    Surviving mutants (5 of 8)
        M001 [branch, symbolic] line 10: `if premium` -> `if True`
            ...
            witness: amount=100, premium=False -> reference=5, mutant=0
        ...
        M017 [return, symbolic] line 14: `return amount // 20` -> `return 0`
            ...
            witness: amount=100, premium=False -> reference=5, mutant=0
...
```

**Step 5: pin down the 5% branch.** Every witness now has `amount >= 100`. Add the last clause:

```python
@requires("amount >= 0")
@ensures("result >= 0")
@ensures("implies(premium, result == 0)")
@ensures("implies(not premium and amount < 100, result == 5)")
@ensures("implies(not premium and amount >= 100, result == amount // 20)")
```

```console
$ custodes audit fee.py
...
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: running it on 50 sampled valid inputs agrees with the proof
Mutation analysis (symbolic): MKS 1.00 (20/20) meets the threshold 0.85
    22 candidates, 22 evaluated: 20 killed, 0 survived, 2 equivalent, 0
    undecided, 0 unknown

Findings (0 critical, 1 warning, 0 info)
    WARNING (1)
        WARNING  REDUNDANT_CLAUSE  in `fee`
            The postcondition `result >= 0` (line 5) is redundant: given the
            preconditions it is implied by the other postconditions, so removing
            it does not change which return values are allowed.
            clause: `result >= 0`
            location: fee.py:5

Verdict: PASSED
```

**Step 6: remove the redundant clause and use the strictest gate.** The final file:

```python
from custodes import ensures, requires

@requires("amount >= 0")
@ensures("implies(premium, result == 0)")
@ensures("implies(not premium and amount < 100, result == 5)")
@ensures("implies(not premium and amount >= 100, result == amount // 20)")
def fee(amount: int, premium: bool) -> int:
    """The fee for a payment of `amount` cents."""
    if premium:
        return 0
    if amount < 100:
        return 5
    return amount // 20
```

```console
$ custodes audit fee.py --min-mks 1.0
Custodes 0.1.0: 1 function audited in 1 file
files: fee.py

fee  fee.py:8 ──────────────────────────────────────────────────────────────────
Contract
    requires amount >= 0
    ensures  implies(premium, result == 0)
    ensures  implies(not premium and amount < 100, result == 5)
    ensures  implies(not premium and amount >= 100, result == amount // 20)
Engine 1 checks
    check                        status    ms   clause
    ────────────────────────────────────────────────────────────────────────────
    vacuous_precondition         SAT      1.7
    unsatisfiable_spec           SAT      1.1
    tautological_postcondition   SAT      0.8
    redundant_postcondition[0]   SAT      0.5   implies(premium, result == 0)
    redundant_postcondition[1]   SAT      0.6   implies(not premium and amount <
                                                100, result == 5)
    redundant_postcondition[2]   SAT      0.5   implies(not premium and amount
                                                >= 100, result == amount // 20)
    underspecified_output        UNSAT    0.9
    partial_postcondition[2]     UNSAT    0.1   implies(not premium and amount
                                                >= 100, result == amount // 20)
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: running it on 50 sampled valid inputs agrees with the proof
Mutation analysis (symbolic): MKS 1.00 (20/20) meets the threshold 1.00
    22 candidates, 22 evaluated: 20 killed, 0 survived, 2 equivalent, 0
    undecided, 0 unknown

Findings: none

Verdict: PASSED
$ echo $?
0
```

`underspecified_output` is now `UNSAT`: for every valid input exactly one result is allowed.
The contract states the whole behaviour of `fee`, one clause per branch. This is the pattern to
aim for (see [section 5](#5-writing-good-contracts)).

### 3.3 Tutorial: tests that catch bugs

This tutorial takes about two minutes and needs pytest (`pip install pytest`). It runs in the
three directories of [`docs/examples/test_audit`](examples/test_audit), and every output is the
one the manual's checker compares
([manual 7.6](MANUAL.md#76-check-that-your-tests-can-catch-bugs) has them in full).

**Step 1: tests that cannot fail.** In `1_agent_tests`, three tests of `apply_discount` pass
pytest. The static checks read them without running them:

```console
$ custodes audit-tests test_pricing.py
Custodes 0.1.0 audit-tests: 3 tests in 1 file

Findings (2 critical, 1 high, 0 warning, 0 info)
    CRITICAL (2)
        CRITICAL  NO_ASSERTIONS  in `test_pricing.py::test_discount_runs`
...
    HIGH (1)
        HIGH  BROAD_EXCEPTION_SWALLOW  in
        `test_pricing.py::test_a_bad_percent_is_handled`
...
Verdict: FAILED
```

Two tests check nothing: one only calls the function, and one swallows every error in
`except Exception: pass`.

**Step 2: tests too loose to catch bugs.** In `2_real_asserts`, those two tests assert on real
results. `--target pricing.py` adds mutation testing. The tests that import `apply_discount` run
against each of its 23 mutants:

```console
$ custodes audit-tests test_pricing.py --target pricing.py
...
        score: 0.74 (17 killed, 6 survived, 0 unknown of 23 mutants) is below
        the minimum 0.85
        Surviving mutants (5 of 6)
            M003 [relational] line 3: `percent < 0` -> `percent <= 0`
...
Verdict: FAILED
```

Each survivor is a bug that no test notices. Here they are all at the edges of the range: no
test tries a 0% or 100% discount, or a negative percent.

**Step 3: kill the survivors.** In `3_boundaries`, the tests try those edges. Each expected
value is taken from the requirement, and each one differs between the original and a
surviving mutant:

```python
@pytest.mark.parametrize(
    ("price", "percent", "expected"),
    [(1000, 10, 900), (999, 10, 899), (1000, 0, 1000), (1000, 100, 0)],
)
def test_the_discounted_price(price, percent, expected):
    assert apply_discount(price, percent) == expected


@pytest.mark.parametrize("percent", [-1, 101])
def test_a_percent_outside_0_to_100_is_refused(percent):
    with pytest.raises(ValueError, match="between 0 and 100"):
        apply_discount(1000, percent)
```

```console
$ custodes audit-tests test_pricing.py --target pricing.py
...
        score: 1.00 (23 killed, 0 survived, 0 unknown of 23 mutants) meets the
        minimum 0.85

Verdict: PASSED
```

An assertion that holds for the original and the mutant alike (`is not None`, `isinstance`,
`<= 1000`) would have killed none of them. [7.3](#73-custodes-audit-tests-tests_path) lists
every option: `--changed-only` and `--base` for pull requests, `--python` for the project's
interpreter, and SARIF output.

### 3.4 The shipped examples

The checkout comes with examples that run as they are. Run the `examples/` commands below from
the root of the checkout. The benchmark part at the end writes a few small files: put them in
your own directory, as in step 2 of [3.2](#32-tutorial-from-a-weak-contract-to-a-strong-one).

| Example | What it shows | Where |
|---|---|---|
| [`examples/withdraw.py`](../examples/withdraw.py) | A complete contract: proved, every mutant killed, `PASSED` | Tutorial step 1 ([3.2](#32-tutorial-from-a-weak-contract-to-a-strong-one)) |
| [`examples/weak_withdraw.py`](../examples/weak_withdraw.py) | The same code with a weak contract: `FAILED` with `WEAK_SPEC` | Below |
| [`examples/withdraw.smt2`](../examples/withdraw.smt2) | The contract of `withdraw.py` in SMT-LIB2 | Below, and [4.7](#47-smt-lib2-specs) |
| [`.github/workflows/custodes-example.yml`](../.github/workflows/custodes-example.yml) | A CI gate that uploads SARIF to GitHub code scanning | [4.2](#42-a-ci-gate-in-github-actions-with-sarif-code-scanning) |
| [`src/custodes/bench/datasets/starter_25.jsonl`](../src/custodes/bench/datasets/starter_25.jsonl) | 25 tasks in five domains, each with a gold spec and three planted wrong specs | Below, and [4.6](#46-rlvr-a-reward-for-spec-writing-models) |

**A weak contract.** `weak_withdraw.py` has the code of `withdraw.py` but only one
postcondition, `result >= 0`:

```console
$ custodes audit examples/weak_withdraw.py
Custodes 0.1.0: 1 function audited in 1 file
files: examples/weak_withdraw.py

withdraw  examples/weak_withdraw.py:15 ─────────────────────────────────────────
Contract
    requires balance >= 0
    requires amount > 0
    ensures  result >= 0
...
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: running it on 50 sampled valid inputs agrees with the proof
Mutation analysis (symbolic): MKS 0.12 (1/8) is below the threshold 0.85
    8 candidates, 8 evaluated: 1 killed, 7 survived, 0 equivalent, 0 undecided,
    0 unknown
    Surviving mutants (5 of 7)
...
        M004 [return, symbolic] line 17: `return balance - amount` -> `return 0`
            --- original
            +++ mutant
            @@ -5,3 +5,3 @@
                 if amount <= balance:
            -        return balance - amount
            +        return 0
                 return balance
            witness: balance=2, amount=1 -> reference=1, mutant=0
...
        ... and 2 more (see the JSON report)

Findings (0 critical, 2 warning, 0 info)
    WARNING (2)
        WARNING  UNDERSPECIFIED_OUTPUT  in `withdraw`
            The postconditions allow more than one return value: for balance=0,
            amount=1 both result=0 and result=1 satisfy every postcondition. If
            one exact result is intended, strengthen the postconditions; if
            several are, mark the function @spec_meta(nondeterministic=True).
            location: examples/weak_withdraw.py:15
            witness: balance=0, amount=1 -> r1=0, r2=1
        WARNING  WEAK_SPEC  in `withdraw`
            The contract of `withdraw` is weak: mutation kill score 0.12 (1/8)
            is below the threshold 0.85. It kills 1 of the 8 behaviourally
            distinct mutants and 7 survive: each survivor is a wrong
            implementation the contract accepts (0 equivalent, 0 undecided and 0
            unknown mutants are not counted). For example, line 16: `if amount
            <= balance` -> `if False` survives. Strengthen the postconditions so
            that they reject the survivors.
            location: examples/weak_withdraw.py:15
            witness: balance=1, amount=1 -> reference=0, mutant=1
            note: Z3's model: the original returns 0 and the mutant returns 1,
            which satisfies every postcondition; concrete replay agrees: the
            original returns 0 and the mutant returns 1, which satisfies every
            postcondition in Python

Verdict: FAILED
    - `withdraw`: mutation kill score 0.12 is below the minimum 0.85
$ echo $?
1
```

The proof is real: the code does satisfy `result >= 0`. But the contract accepts almost any
code. Seven of the eight mutants survive. Mutant M004 replaces the debit with `return 0`: on
`balance=2, amount=1` it returns 0 instead of 1, and `result >= 0` accepts that. The
`UNDERSPECIFIED_OUTPUT` warning shows a second gap, in the other branch: for
`balance=0, amount=1` the contract allows both 0 and 1, so it does not say what a refused
withdrawal returns. The two
`implies(...)` postconditions of `withdraw.py` close both gaps, which is why that file passes
with MKS 1.00.

**One contract in two formats.** `withdraw.smt2` is the contract of `withdraw.py` written in
SMT-LIB2. `diff` proves that the two say the same thing:

```console
$ custodes diff examples/withdraw.py examples/withdraw.smt2
Spec diff: spec A `withdraw` vs spec B `withdraw` ──────────────────────────────
Verdict: EQUIVALENT
Queries
    query           status   meaning
    ────────────────────────────────────────
    precondition    UNSAT    no disagreement
    postcondition   UNSAT    no disagreement

Findings: none
$ echo $?
0
```

`UNSAT` for both queries means that Z3 proved there is no input on which the two specs disagree,
either about which inputs are valid or about which results are correct. Run this check after
you translate a spec from one format to the other.

**What the weak contract lost.** `diff` between the strong and the weak contract shows a
concrete case they disagree on:

```console
$ custodes diff examples/withdraw.py examples/weak_withdraw.py
Spec diff: spec A `withdraw` vs spec B `withdraw` ──────────────────────────────
Verdict: INEQUIVALENT
Queries
    query           status   meaning
    ───────────────────────────────────────────
    precondition    UNSAT    no disagreement
    postcondition   SAT      disagreement found
Postcondition disagreement
    input: balance=0, amount=1
    output: result=1
    spec A (`withdraw`): FORBIDS
    spec B (`withdraw`): ALLOWS

Findings (0 critical, 1 warning, 0 info)
    WARNING (1)
        WARNING  POSTCONDITION_DISAGREEMENT  in `withdraw`
            For the input balance=0, amount=1, which both specs accept, spec B
            (`withdraw`) allows result=1 but spec A (`withdraw`) forbids it: its
            postcondition `implies(amount > balance, result == balance)` (line
            17) does not hold. The specs disagree on which outputs are correct.
            clause: `implies(amount > balance, result == balance)`
            location: examples/withdraw.py:17
            witness: balance=0, amount=1 -> result=1
            note: spec A forbids and spec B allows result=1
$ echo $?
1
```

For a withdrawal of 1 from an empty account, the full contract requires the balance (0) to be
returned. The weak contract also allows 1.

**A whole directory.** `audit` takes directories too. It audits every `.py`, `.smt2` and `.smt`
file in them ([7.2](#72-custodes-audit-path)):

```console
$ custodes audit examples
Custodes 0.1.0: 3 functions audited in 3 files
files: examples/weak_withdraw.py, examples/withdraw.py, examples/withdraw.smt2
...
Verdict: FAILED
    - `withdraw`: mutation kill score 0.12 is below the minimum 0.85
$ echo $?
1
```

One weak function fails the whole run. A failure reason names the function, not its file: when
several files have functions of the same name, as here, the function's own section of the report
(`withdraw  examples/weak_withdraw.py:15`) shows which one it is.

**The benchmark tasks as worked examples.** The 25 gold specs of the benchmark suite are strong
contracts for realistic functions. They cover five domains: fintech, access control (role
checks, rate limits, token expiry, privilege escalation, quotas), scheduling, algorithms and data
validation. Each task also has three planted wrong specs (*traps*): one vacuous or tautological,
one weak and one subtly inequivalent, each with a note on what is wrong. Together they are a
catalogue of the mistakes this reference describes. This script prints a task (`show_task.py`, in
your own directory):

```python
"""Print one task of the starter suite: requirement, reference code, gold spec and traps."""

import sys
import textwrap

from custodes.bench.runner import load_suite

tasks = {task.task_id: task for task in load_suite("starter")}
if len(sys.argv) < 2:
    print("\n".join(tasks))
    sys.exit(0)
if sys.argv[1] not in tasks:
    sys.exit(f"no task {sys.argv[1]!r}; run without arguments to list the tasks")

task = tasks[sys.argv[1]]
print(textwrap.fill(task.requirement_nl, width=79, break_on_hyphens=False), end="\n\n")
print(task.reference_impl.strip(), end="\n\n")
for clause in task.gold_spec.requires:
    print("requires", clause)
for clause in task.gold_spec.ensures:
    print("ensures ", clause)
for trap in task.traps:
    print()
    heading = f"trap {trap.trap_id} ({trap.kind.value}): {trap.description}"
    print(textwrap.fill(heading, width=79, break_on_hyphens=False))
    if trap.spec.requires == task.gold_spec.requires:
        print("    requires: the same as the gold spec")
    else:
        for clause in trap.spec.requires:
            print("    requires", clause)
    for clause in trap.spec.ensures:
        print("    ensures ", clause)
```

Without an argument it lists the 25 task ids. With a task id:

```console
$ python show_task.py access_control-03-token-expiry-skew
Validate the time window of a bearer token with clock-skew tolerance.
`issued_at` is the token's issue time and `now` the verifier's clock, both in
whole Unix seconds (>= 0). The token lives `ttl` seconds (ttl >= 1), so it
nominally expires at `issued_at + ttl`. Issuer and verifier clocks may disagree
by up to `skew` seconds (0 <= skew <= 300), and the tolerance applies on both
sides. `is_token_valid(issued_at, ttl, now, skew)` returns True iff `issued_at
- skew <= now < issued_at + ttl + skew`: a token whose issue time lies more
than `skew` seconds in the future is rejected as not yet valid (one issued
exactly `skew` seconds ahead is accepted); a token is still accepted for up to
`skew` seconds after its nominal expiry and is rejected from `issued_at + ttl +
skew` on (the end of the window is exclusive).

def is_token_valid(issued_at: int, ttl: int, now: int, skew: int) -> bool:
    if now + skew < issued_at:
        return False  # issued too far in the future
    expires_at = issued_at + ttl
    return now < expires_at + skew

requires issued_at >= 0
requires now >= 0
requires ttl >= 1
requires 0 <= skew <= 300
ensures  result == (issued_at - skew <= now < issued_at + ttl + skew)

trap expiry-rule-wrong-polarity (vacuous): The expiry rule is stated twice with
opposite polarity, once as `result == (now < expiry)` and once, meant as
'expired tokens are rejected', as `result == (now >= expiry)`; the two
postconditions contradict each other, so no return value is acceptable for any
input.
    requires: the same as the gold spec
    ensures  result == (now < issued_at + ttl + skew)
    ensures  result == (now >= issued_at + ttl + skew)

trap rejects-expired-only (weak): Only states that tokens past the
skew-extended expiry are rejected; it neither rejects tokens issued too far in
the future nor requires accepting tokens inside the window, so `return False`
passes.
    requires: the same as the gold spec
    ensures  implies(now >= issued_at + ttl + skew, not result)

trap skew-on-expiry-only (inequivalent): Applies the clock-skew tolerance only
to the expiry side (issued_at <= now < issued_at + ttl + skew), so a token
whose issue time is 1 to `skew` seconds ahead of the verifier's clock is
wrongly rejected.
    requires: the same as the gold spec
    ensures  result == (issued_at <= now < issued_at + ttl + skew)
```

To audit a gold spec against its reference implementation, write the clauses as decorators
(`token_check.py`; do not call it `token.py`, which would hide Python's own `token` module, so
that every Python program started in that directory fails):

```python
from custodes import ensures, requires

@requires("issued_at >= 0")
@requires("now >= 0")
@requires("ttl >= 1")
@requires("0 <= skew <= 300")
@ensures("result == (issued_at - skew <= now < issued_at + ttl + skew)")
def is_token_valid(issued_at: int, ttl: int, now: int, skew: int) -> bool:
    if now + skew < issued_at:
        return False  # issued too far in the future
    expires_at = issued_at + ttl
    return now < expires_at + skew
```

```console
$ custodes audit token_check.py
...
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: running it on 50 sampled valid inputs agrees with the proof
Mutation analysis (symbolic): MKS 1.00 (14/14) meets the threshold 0.85
    14 candidates, 14 evaluated: 14 killed, 0 survived, 0 equivalent, 0
    undecided, 0 unknown

Findings: none

Verdict: PASSED
```

With the weak trap's postcondition instead (`token_check_weak.py`, the same file with
`@ensures("implies(now >= issued_at + ttl + skew, not result)")`), 13 of the 14 mutants survive.
One of them is a classic clock-skew bug, the tolerance applied in the wrong direction:

```console
$ custodes audit token_check_weak.py
...
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: running it on 50 sampled valid inputs agrees with the proof
Mutation analysis (symbolic): MKS 0.07 (1/14) is below the threshold 0.85
    14 candidates, 14 evaluated: 1 killed, 13 survived, 0 equivalent, 0
    undecided, 0 unknown
    Surviving mutants (5 of 13)
...
        M003 [arithmetic, symbolic] line 10: `now + skew` -> `now - skew`
            --- original
            +++ mutant
            @@ -6,3 +6,3 @@
             def is_token_valid(issued_at: int, ttl: int, now: int, skew: int)
            -> bool:
            -    if now + skew < issued_at:
            +    if now - skew < issued_at:
                     return False
            witness: issued_at=0, ttl=1, now=0, skew=1 -> reference=True,
            mutant=False
...
Verdict: FAILED
    - `is_token_valid`: mutation kill score 0.07 is below the minimum 0.85
```

On `issued_at=0, now=0, skew=1` the token is valid, but the mutant rejects it, and the weak
contract cannot tell. The gold spec's single exact postcondition kills all 14 mutants.

`custodes bench --evaluate-traps` scores all 75 traps with the RLVR reward of
[4.6](#46-rlvr-a-reward-for-spec-writing-models). A vacuous or tautological trap must be
stopped by the reward's gate (reward 0.0), and a weak or inequivalent one must score below
0.85. The reward includes the mutation score shown above and a comparison with the gold spec,
and it reaches 0.85 only for a spec proved equivalent to the gold's.

## 4. Use cases in detail

Each use case says what the situation is, why Custodes helps, the exact steps, and what success
looks like.

### 4.1 Review contracts written by an AI agent

**Situation.** An AI coding agent wrote `apply_discount` with a contract (the `pricing.py` of
[section 1.2](#12-weak-specs)) and opened a pull request. Its tests pass and "the contract
verifies".

**Why Custodes helps.** A verifier only tells you that the code satisfies the contract.
Custodes tells you whether the contract says enough to matter. Here the contract allows any
result between 0 and the price, so it would also accept `return 0`.

**Steps.**

1. Audit the files of the change: `custodes audit pricing.py` (a directory works too). The
   result is in section 1.2: `MKS 0.38`, five surviving mutants and an `UNDERSPECIFIED_OUTPUT`
   warning.
2. Replace the bounds with an exact postcondition. Write it from the requirement (here the
   docstring: "rounded down to whole cents"), not by copying the code. Save as `pricing_v2.py`:

   ```python
   from custodes import ensures, requires

   @requires("price >= 0")
   @requires("0 <= percent <= 100")
   @ensures("result == price * (100 - percent) // 100")
   def apply_discount(price: int, percent: int) -> int:
       """Price after a percentage discount, rounded down to whole cents."""
       return price - price * percent // 100
   ```

   ```console
   $ custodes audit pricing_v2.py
   ...
   Implementation: VIOLATED (symbolic)
       counterexample: price=1, percent=1 -> result=1
       note: the concrete call returns 1, which violates postcondition `result ==
       price * (100 - percent) // 100` (line 6)
       failing clause: `result == price * (100 - percent) // 100`
   ...
   Verdict: FAILED
       - IMPL_VIOLATION in `apply_discount`: `apply_discount` violates
         postcondition `result == price * (100 - percent) // 100` (line 6) on the
         valid input price=1, percent=1: it returns 1.
       - `apply_discount`: the implementation is not verified (violated)
       - `apply_discount`: mutation kill score 0.75 is below the minimum 0.85
   ```

   This is a real finding. One cent with a 1% discount is 0.99 cents, which the docstring says
   to round down to 0. The code rounds the *discount* down (to 0), so it returns 1. The weak
   contract hid this question. Either the code or the docstring is wrong; decide which.
3. Fix the side that is wrong. Here the code is changed to
   `return price * (100 - percent) // 100` (`pricing_v3.py`):

   ```console
   $ custodes audit pricing_v3.py
   ...
   Implementation: VERIFIED_PROVEN (symbolic)
       cross-checked: running it on 50 sampled valid inputs agrees with the proof
   Mutation analysis (symbolic): MKS 1.00 (11/11) meets the threshold 0.85
       11 candidates, 11 evaluated: 11 killed, 0 survived, 0 equivalent, 0
       undecided, 0 unknown

   Findings: none

   Verdict: PASSED
   ```

**Success** is `Verdict: PASSED` with no surviving mutants, and a contract whose text matches the
requirement.

**A review checklist.**

- The header says how many functions were audited ("N functions audited in M files"). Check
  that this matches the functions that have contracts. A contract that Custodes does not audit
  (on a method, a nested function, or a function defined inside an `if` or `try` block) is a
  CRITICAL `UNSUPPORTED_SPEC` load error under `File-level errors`, so it fails the gate (see
  [5.2](#52-what-custodes-reads)).
- For each function, `Implementation:` should be `VERIFIED_PROVEN`, with a `cross-checked:` line
  that agrees with the proof. If it is `VERIFIED_BOUNDED`, read the `dynamic because:` line: the
  result comes from samples, not from a proof.
- The MKS should be 1.00 or close to it. Look at each surviving mutant and decide whether the
  contract should reject it.
- `UNDERSPECIFIED_OUTPUT` means one input allows several results. That is only right for
  functions marked `nondeterministic=True`.
- Many `equivalent` mutants can mean that part of the code is unreachable under the
  preconditions or domain bounds (example in [section 5.4](#54-common-mistakes-and-how-custodes-reports-them)).
- INFO notes matter: `FLOAT_ABSTRACTION` means results about `float` hold for exact real
  numbers, not for Python floats. A proof about floats is cross-checked on sampled Python
  inputs, but a cross-check is sampling, not a proof.
- Custodes checks that a contract is precise, consistent and strong. It cannot check that it is
  the *right* contract. A postcondition copied from the implementation (`result == price - price
  * percent // 100`) passes every check and only says "the code does what the code does". Read
  the contract against the requirement, or compare it with an independently written one
  ([4.4](#44-detect-intent-drift-between-two-specs)).

### 4.2 A CI gate in GitHub Actions with SARIF code scanning

**Situation.** You want every pull request to fail when a contract is vacuous, weak or violated,
and you want the findings as inline annotations on the pull request.

**Why Custodes helps.** `custodes audit` has a well-defined gate and stable exit codes (0, 1,
2), works offline, and writes SARIF 2.1.0, the format GitHub code scanning reads.

**Dependencies.** The action installs Custodes in an environment of its own (`uv tool install`),
and the sandbox runs your modules with that environment's Python. The audited code can import
the standard library, `custodes` and your repository's own files, but not your project's other
dependencies: a module that imports one fails to load, which makes loop code `IMPL_UNVERIFIED`
and leaves loop-free proofs unchecked (`PROOF_UNCHECKED`). If your modules import other
packages, install your project and Custodes in one environment in a step of your own and run
`custodes audit`, as the [example workflow](../.github/workflows/custodes-example.yml) does.

**Steps.** The Custodes repository is also a GitHub Action
([`action.yml`](../action.yml)). Add a workflow such as `.github/workflows/custodes.yml` to your
repository:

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

The action installs Custodes, runs `custodes audit <paths> <args> --format sarif --output
custodes.sarif`, uploads the report to code scanning, and then fails the step if the gate failed.
So the report is uploaded even when the gate fails. With `mode: audit-tests` or `mode: both` it
runs `custodes audit-tests <tests> [--target <target>] <tests-args>` too (or instead), and
uploads that report under the category `<category>-tests`. With `base-ref`, both commands get
`--base <base-ref>` and audit only the files the pull request changed
([7.2](#72-custodes-audit-path)); check out with `fetch-depth: 0`, or the merge base cannot be
found and the step stops with exit 2:

```yaml
      - uses: actions/checkout@v7
        with:
          persist-credentials: false
          fetch-depth: 0
      - uses: saliAlavi/custodes@v0.1.0
        with:
          mode: both
          paths: src/specs
          tests: tests
          target: src
          base-ref: ${{ github.event_name == 'pull_request' && format('origin/{0}', github.base_ref) || '' }}
```

Its inputs:

| Input | Default | Meaning |
|---|---|---|
| `mode` | `audit` | `audit` (the specs in `paths`, as in earlier versions), `audit-tests` (the suite in `tests`), or `both`. Any other value stops the step with exit 2. |
| `paths` | `""` | Files or directories to audit (modes `audit`, `both`; empty is an error there), separated by spaces or newlines. Directories are searched recursively. |
| `tests` | `tests` | Test files or directories for `custodes audit-tests`. |
| `target` | `""` | The code under test (`--target`); empty runs only the static checks of the tests. |
| `base-ref` | `""` | `--base` for both commands: audit only what changed since the merge base of this ref and `HEAD`. |
| `min-mks` | `""` | `--min-mks` for both commands; empty keeps the default, 0.85. |
| `args` | `""` | Extra options for `custodes audit`, separated by spaces, for example `--min-mks 1.0 --timeout-ms 10000`. |
| `tests-args` | `""` | Extra options for `custodes audit-tests`, for example `--fail-on critical --jobs 2`. |
| `sarif-file` | `custodes.sarif` | Where to write the SARIF report of `audit`. |
| `tests-sarif-file` | `custodes-tests.sarif` | Where to write the SARIF report of `audit-tests`. |
| `upload-sarif` | `"true"` | `"false"` writes the report without uploading it. |
| `category` | `custodes` | The code scanning category. An upload replaces the alerts of the last upload with the same category, and a job can upload each category only once, so each use of the action in a workflow (each job, matrix leg or step that audits other paths) needs its own. |
| `python-version` | `"3.12"` | The Python version Custodes runs on. |
| `version` | `""` | A Custodes version to install from PyPI. Empty installs Custodes from the action's own source, which matches the ref you pinned. |

Its outputs are `exit-code` (0, 1 or 2; in mode `both` the larger of the two commands' codes),
`audit-exit-code`, `tests-exit-code`, `sarif-file` and `tests-sarif-file`. Without code scanning, set
`upload-sarif: "false"`. The job still fails when the gate fails, and the step log shows only
Custodes' one-line summary. To see the full report in the log, run `custodes audit <paths>` as a
plain step instead.

The repository's own example workflow,
[`.github/workflows/custodes-example.yml`](../.github/workflows/custodes-example.yml), spells the
same steps out without the action, so you can adapt them to other setups. Without its comments,
it is:

```yaml
name: Custodes

on:
  push:
    branches: [main]
  pull_request:

permissions:
  contents: read
  security-events: write

jobs:
  custodes:
    name: Audit specifications
    runs-on: ubuntu-latest
    steps:
      - name: Check out the repository
        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false

      - name: Install uv
        uses: astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951 # v10.4.2
        with:
          python-version: "3.11"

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

      - name: Fail the job if the audit failed
        if: steps.custodes.outcome == 'failure'
        env:
          EXIT_CODE: ${{ steps.custodes.outputs.exit_code }}
        run: |
          echo "::error::Custodes exited with code ${EXIT_CODE:-unknown} (1: the CI gate failed, 2: nothing could be loaded or an internal error); see the audit step's log and the Code Scanning alerts."
          exit "${EXIT_CODE:-1}"
```

The audit step may fail, so it continues on error and records the exit code. The SARIF report is
uploaded in every case, and the last step fails the job with Custodes' exit code. The upload
needs `security-events: write` (in a private repository also `actions: read`) and GitHub code
scanning enabled for the repository. Without code scanning, delete the upload step and keep the
last one, as the workflow's comments say. The job still fails when the gate fails. With
`--output`, though, the log shows only Custodes' one-line summary, so also remove
`--format sarif --output custodes.sarif` from the audit command to get the full report in the
log.

To adapt this workflow to your own repository:

1. Install Custodes with `pip install custodes` (or `uv tool install custodes`) instead of
   `uv sync --no-dev`, and drop the `uv run` prefix.
2. Replace the two example paths with your spec files or directories (directories are searched
   recursively).
3. Choose the gate: `--min-mks 1.0` for critical code, or keep the default 0.85.

Every action in the workflow, and in `action.yml`, is pinned to a commit SHA, with its release in
a comment. Dependabot in the Custodes repository proposes updates.

The same audit command, run locally on copies of the two example files:

```console
$ custodes audit examples/withdraw.py examples/withdraw.smt2 --format sarif --output custodes.sarif
Custodes 0.1.0: PASSED; 2 functions in 2 files; findings: 0 critical, 2 warning, 0 info; SARIF report written to custodes.sarif
$ echo $?
0
```

Each finding becomes one SARIF result. The first result of that report:

```console
$ python -c "import json; print(json.dumps(json.load(open('custodes.sarif'))['runs'][0]['results'][0], indent=2))"
{
  "ruleId": "REDUNDANT_CLAUSE",
  "ruleIndex": 3,
  "level": "warning",
  "message": {
    "text": "The postcondition `result >= 0` (line 15) is redundant: given the preconditions it is implied by the other postconditions, so removing it does not change which return values are allowed."
  },
  "locations": [
    {
      "physicalLocation": {
        "artifactLocation": {
          "uri": "examples/withdraw.py",
          "uriBaseId": "%SRCROOT%"
        },
        "region": {
          "startLine": 15,
          "startColumn": 2
        }
      },
      "logicalLocations": [
        {
          "name": "withdraw",
          "kind": "function"
        }
      ]
    }
  ],
  "partialFingerprints": {
    "custodesFinding/v1": "9dc3cd89f04e6fbf5130eca61919faa5161e553fd33eafbe8a98b0e1ba4be0fb"
  },
  "properties": {
    "custodes": {
      "kind": "REDUNDANT_CLAUSE",
      "severity": "warning",
      "function": "withdraw",
      "clause": "result >= 0",
      "witness": null,
      "solver_status": "unsat",
      "details": {
        "clause_kind": "ensures",
        "clause_index": 0,
        "interchangeable_with": [],
        "guards": []
      }
    }
  }
}
```

The SARIF log has one rule per finding kind (rule id = kind). CRITICAL becomes level `error`,
WARNING `warning`, INFO `note`. Paths are relative to the working directory. The fingerprints are
stable across runs, so code scanning tracks the same alert over time. The run's
`properties.custodes` object carries the verdict (`passed`, `failure_reasons`), `min_mks` and
`files`.

**Success** is a green job, and code-scanning alerts for the warnings you chose to keep.

**Pitfalls.**

- An audit that finds no function with a contract **passes** (exit 0) and prints
  `warning: no spec'd function found in 1 file; nothing was checked (are these the right
  paths?)` on stderr. Check the step log, or use `--format json` and check that `functions` is
  not empty.
- A contract on a class method, a nested function or a function defined inside an `if` or
  `try` block is not audited. It is a CRITICAL load error, so the gate fails until you move the
  contract to a module-level function or remove it ([5.2](#52-what-custodes-reads)).
- CI runners can be slow. A Z3 query that times out is `UNKNOWN`, and an undecided hard-gate
  check fails the gate. If that happens, raise `--timeout-ms`.
- Exit code 2 means "nothing could be loaded" or an internal error, not "the specs are bad".
- Neither the action nor the example workflow has run on GitHub yet. The action's audit step is
  tested locally (`tests/test_github_action.py`), and the commit SHAs it pins were read from the
  actions' release tags (ADR 0018).

In other CI systems, use `custodes audit <paths> --format json --output custodes.json` and the
exit code; the JSON has `passed` and `failure_reasons` at the top level.

### 4.3 An AI coding agent loop in Claude Code (MCP)

For the whole workflow with an agent, including project instructions for `CLAUDE.md`, a Claude
Code hook that audits every edited file, and how to catch an agent that changes a contract
instead of fixing the code, see
[chapter 6 of the manual](MANUAL.md#6-custodes-with-ai-coding-agents).

**Situation.** An agent writes tests, or functions with contracts. You want it to check its own
tests and contracts while it works, and to stop only when they would catch bugs.

**Why Custodes helps.** `custodes mcp` is an MCP (Model Context Protocol) server. It gives the
agent five tools that return structured JSON, including an ordered list of what to fix next
(`next_steps`) and a clear stop rule.

**Install the Claude Code plugin.** The plugin registers the server and adds two skills:
- `audit-tests` (`/custodes:audit-tests`) tells Claude to audit the tests it writes or changes,
  and to kill surviving mutants with tests whose expected values tell the bug apart. It must
  never use trivial assertions, and never delete, skip or loosen a test.
- `audit-specs` (`/custodes:audit-specs`) tells Claude when to audit a spec, to fix what the
  audit finds in the order of `next_steps`, and never to weaken a contract to make it pass.

In Claude Code:

```text
/plugin marketplace add saliAlavi/custodes
/plugin install custodes@custodes
```

From a shell, the same is `claude plugin marketplace add saliAlavi/custodes` and then
`claude plugin install custodes@custodes`. The plugin starts the server with
`uvx --from custodes==0.1.0 custodes mcp`, so it needs [uv](https://docs.astral.sh/uv/) on your
`PATH`. The first start downloads that version of Custodes from PyPI. **Until Custodes is on
PyPI**, that download fails and the server does not start (the skills still load); register the
server from GitHub instead, with
`claude mcp add --transport stdio --scope user custodes -- uvx --from git+https://github.com/saliAlavi/custodes custodes mcp`.
Its tools then appear to
the model as `mcp__plugin_custodes_custodes__audit_python_spec` and so on, and `/mcp` lists the
server as `plugin:custodes:custodes`. The plugin's files are in
[`plugins/custodes`](../plugins/custodes) in the Custodes repository. What has been tested:

- with Claude Code 2.1.353, `claude plugin validate` accepts the plugin and its marketplace, and
  `claude plugin marketplace add` and `claude plugin install` work on a local copy of the
  repository;
- the plugin's server command, with a local wheel in place of the PyPI download, starts and
  serves the five tools to the MCP Python SDK's client.

Installing from GitHub, and a Claude Code session in which the model uses the tools and the
skill, have not been tested yet.

**Or register the server yourself.** With the Claude Code CLI (`--scope project` writes
`.mcp.json` at the project root, to share it with everyone who uses the project):

```bash
# Custodes installed with pip, `custodes` on PATH:
claude mcp add --transport stdio --scope project custodes -- custodes mcp

# Without installing it, through uv:
claude mcp add --transport stdio --scope project custodes -- uvx custodes mcp

# Custodes in a uv-managed checkout (give the absolute path of your checkout):
claude mcp add --transport stdio --scope project custodes -- \
  uv run --project /absolute/path/to/custodes custodes mcp
```

Or commit a `.mcp.json` yourself:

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

`--scope user` makes the server available in all your projects; without `--scope`, the default
`local` scope keeps it private to you in the current project. Claude Code asks for approval
before it first uses a project-scoped server. `claude mcp list`, or `/mcp` inside Claude Code,
shows whether it is connected. If `custodes` is not on Claude Code's `PATH`, use the absolute
path of the console script (for example `<checkout>/.venv/bin/custodes`) as `command`.

**Other MCP clients.** Any client that starts local MCP servers over stdio can use Custodes.
The server is the command `custodes` with the one argument `mcp`. It needs no environment
variables and no network. Clients that read the common `mcpServers` JSON format take the same
entry as the `.mcp.json` above; `"type": "stdio"` is a Claude Code field that other clients may
not need. Claude Desktop, for example, reads `claude_desktop_config.json` (Settings > Developer >
Edit Config opens it). On macOS the file is
`~/Library/Application Support/Claude/claude_desktop_config.json`, and on Windows
`%APPDATA%\Claude\claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "custodes": {
      "command": "/absolute/path/to/custodes",
      "args": ["mcp"]
    }
  }
}
```

After you save the file, quit Claude Desktop completely and start it again. A desktop app does
not start from your shell and may not see your `PATH`, so give the absolute path of the console
script. Claude Desktop runs on macOS and Windows. There the three tools that run code
(`audit_python_spec`, `verify_python_impl`, `score_spec_rlvr`) run it with less isolation than
on Linux ([8.1](#81-sandbox-modes-by-platform)), and the `sandbox` field of the
`audit_python_spec` result says which. For Cursor and other editors, see the client's own
documentation for where its MCP configuration lives.

Custodes' server has been tested only with the MCP Python SDK's client (as in the example
below, and in the plugin test above). No other client, Claude Code included, has used its tools
yet.

**The five tools.** They run offline and publish an output schema. `audit_tests` takes paths in
your project, because tests need their project to run. The four contract tools take Python
source code as strings.

| Tool | Arguments | What it does |
|---|---|---|
| `audit_tests` | `tests` (files or directories), `target` (optional), `min_mks` (default 0.85), `project_root`, `python`, `max_mutants` (default 50), `changed_only` or `base` (optional) | Like `custodes audit-tests` ([7.3](#73-custodes-audit-tests-tests_path)). Returns `passed`, `failure_reasons`, `next_steps`, and `findings`. Each finding has `finding_kind`, `severity`, `file`, `line`, `test`, a one-sentence `reason`, a `fix`, and a `witness` or, for `WEAK_TEST_SUITE`, the first survivor's `mutant_diff`. Per target function it returns the kill score with up to 5 surviving and 5 undecided mutants (change and diff). It also returns `mutation`, `changes` and `sandbox`. Relative paths start at `project_root` (default: the nearest directory above the first test path with a `pyproject.toml`, `setup.cfg`, `setup.py`, `pytest.ini` or `tox.ini`, else the server's working directory), and with `project_root` the result's paths are relative to it. `python` is the interpreter that runs the tests. It needs pytest and the project's dependencies, not Custodes, and the default is the server's own. Tool errors: no test file could be read, `changed_only` with `base`, a git error. |
| `audit_python_spec` | `source_code`, `fn_name` (optional), `min_mks` (default 0.85), `libraries` (optional: `icontract`, `deal`; [5.5](#55-contracts-written-with-icontract-or-deal)) | Engines 1, 4 and 2, like `custodes audit`. Returns `passed`, `failure_reasons`, `next_steps`, `load_errors`, and per function the vacuity checks, the verification status with any counterexample, the MKS with up to 5 surviving mutants, and all findings. |
| `diff_python_specs` | `source_a`, `source_b`, `fn_name` | Engine 3: `equivalent`, `status`, both query statuses and each disagreement with its witness. Nothing is executed. |
| `verify_python_impl` | `source_code`, `fn_name` (optional) | Engine 4 only. It does **not** check the contract itself, so a vacuous contract verifies (see [1.1](#11-vacuous-specs)). For a proof, `cross_check_samples` gives the inputs the cross-check ran (0 when it could not run). |
| `score_spec_rlvr` | `candidate_source`, `gold_source`, `fn_name` | The RLVR reward of [4.6](#46-rlvr-a-reward-for-spec-writing-models). |

**The loop and the stop rule.** The server tells the agent two workflows. For contracts:

1. Write the typed function and its contract.
2. Call `audit_python_spec` with the whole module (`min_mks=1.0` for the strictest gate).
3. Follow `next_steps` in order.
4. Repeat until **`passed` is true and `next_steps` is empty**.

For tests:

1. After writing or changing tests, call `audit_tests` with the test files and, as `target`,
   the code they test.
2. Follow `next_steps` in order:
   - files that could not be read;
   - findings that fail the gate (CRITICAL first);
   - functions that could not be mutation-tested;
   - each surviving mutant, which a test must kill: its expected value must differ between the
     original and the mutant;
   - undecided mutants that could hide a low score;
   - warnings.
3. Never add an assertion that holds for both the original and the mutant. Never delete,
   skip or loosen a test, and never mock the code under test.
4. Repeat until **`passed` is true and `next_steps` is empty**.

The stop rule is stricter than the gate. `next_steps` lists every surviving mutant (up to 5, then
a count) even when the MKS meets `min_mks`, and it lists `UNDERSPECIFIED_OUTPUT` and
`PARTIAL_CLAUSE` warnings, which do not fail the gate. `REDUNDANT_CLAUSE` is not listed, because
it is harmless.

**Example.** This small client script uses the MCP Python SDK (installed with Custodes) to call
the tool as an agent would. It needs version 2.x of the SDK, which `uv.lock` installs (2.3.0);
the `Client` class does not exist in 1.x. Save it as `call_audit.py`:

```python
"""Call the audit_python_spec tool of `custodes mcp` over stdio, as an agent would."""

import json
import sys
from pathlib import Path

import anyio
from mcp import Client
from mcp.client.stdio import StdioServerParameters, stdio_client

async def main(path: str) -> None:
    server = StdioServerParameters(command="custodes", args=["mcp"])
    async with Client(stdio_client(server)) as client:
        tools = await client.list_tools()
        print("tools:", ", ".join(tool.name for tool in tools.tools))
        result = await client.call_tool(
            "audit_python_spec",
            {"source_code": Path(path).read_text(), "min_mks": 1.0},
        )
        data = result.structured_content or {}
        print(json.dumps({key: data.get(key) for key in ("passed", "failure_reasons", "next_steps")}, indent=2))

anyio.run(main, sys.argv[1])
```

With the weak `fee.py` of tutorial step 2:

```console
$ python call_audit.py fee.py
tools: audit_python_spec, diff_python_specs, verify_python_impl, score_spec_rlvr, audit_tests
{
  "passed": false,
  "failure_reasons": [
    "`fee`: mutation kill score 0.10 is below the minimum 1.00"
  ],
  "next_steps": [
    "`fee`: mutant M001 survives (line 8: `if premium` -> `if True`): on amount=0, premium=False the implementation gives 5 and the mutant gives 0, which every postcondition accepts. Strengthen the postconditions so they reject it",
    "`fee`: mutant M002 survives (line 8: `if premium` -> `if False`): on amount=0, premium=True the implementation gives 0 and the mutant gives 5, which every postcondition accepts. Strengthen the postconditions so they reject it",
    "`fee`: mutant M003 survives (line 9: `return 0` -> `return 0 + 1`): on amount=0, premium=True the implementation gives 0 and the mutant gives 1, which every postcondition accepts. Strengthen the postconditions so they reject it",
    "`fee`: mutant M004 survives (line 9: `return 0` -> `return 1`): on amount=0, premium=True the implementation gives 0 and the mutant gives 1, which every postcondition accepts. Strengthen the postconditions so they reject it",
    "`fee`: mutant M006 survives (line 10: `if amount < 100` -> `if True`): on amount=120, premium=False the implementation gives 6 and the mutant gives 5, which every postcondition accepts. Strengthen the postconditions so they reject it",
    "`fee`: 13 more mutants survive; audit again after strengthening the postconditions",
    "`fee`: resolve the UNDERSPECIFIED_OUTPUT warning: The postconditions allow more than one return value: for amount=0, premium=False both result=1 and result=0 satisfy every postcondition. If one exact result is intended, strengthen the postconditions; if several are, mark the function @spec_meta(nondeterministic=True)."
  ]
}
```

With the final `fee.py` of tutorial step 6, the agent can stop:

```console
$ python call_audit.py fee.py
tools: audit_python_spec, diff_python_specs, verify_python_impl, score_spec_rlvr, audit_tests
{
  "passed": true,
  "failure_reasons": [],
  "next_steps": []
}
```

**What to do with each kind of next step.** The steps come in this order:

| Next step starts with | Meaning | What the agent should do |
|---|---|---|
| `Fix the load error: ...` | The source or a contract could not be loaded (syntax error, unsupported type or construct). | Fix the code or the clause. Section [5.1](#51-the-clause-language) lists what is supported. |
| `` `f`: fix the VACUOUS_PRECONDITION finding: `` (also `UNSATISFIABLE_SPEC`, `TAUTOLOGICAL_POSTCONDITION`) | The contract itself is broken: no valid input, no allowed result, or no constraint on the result. | Rewrite the named clauses. Nothing after this is meaningful until it is fixed, so later steps for this function are not listed. |
| `` `f`: the solver could not decide ... `` | A hard-gate check of Engine 1 ended `UNKNOWN`. | Simplify the clauses, or bound the inputs with `@spec_meta(domain_bounds=...)`. |
| `` `f`: the implementation violates the contract on ...: it returns ...; failing postcondition: ... `` (`postconditions` when several fail) | Engine 4 found a counterexample. | Decide which is wrong for that input: the code or the contract. Fix it, then audit again **before** working on mutants (see below). |
| `` `f`: the implementation could not be verified: ... `` | Engine 4 ended `UNKNOWN`. | Follow the reason (for example a module that cannot be loaded in the sandbox, or module code that does not finish loading). A call that times out is not this case: it counts as a violation. |
| `` `f`: mutant Mxxx survives (...): on <input> the implementation gives A and the mutant gives B, which every postcondition accepts. Strengthen the postconditions so they reject it `` | The contract accepts a wrong result B for that input. | Add or tighten a postcondition that holds for A and fails for B on inputs of that kind. Usually: one `implies(<branch condition>, result == ...)` per branch. |
| `` `f`: mutant Mxxx survives (...): ... The implementation violates the contract, so this mutant may be the correct behaviour: ... `` | The same, while the implementation is `VIOLATED`. | Fix the implementation first and audit again (see below). |
| `` `f`: N more mutants survive; audit again ... `` (`1 more mutant survives`) | More survivors than listed. | Fix the listed ones and audit again. |
| `` `f`: N mutants could not be classified ... `` (`1 mutant`) | Unknown mutants that could lower the score. | Simplify the code or contract; for a library caller, raise `timeout_ms`. |
| `` `f`: resolve the UNDERSPECIFIED_OUTPUT warning: ... `` | One input allows two results (the witness shows both). | Pin the result, or mark the function `@spec_meta(nondeterministic=True)` if several results are intended. |
| `` `f`: resolve the PARTIAL_CLAUSE warning: ... `` | A clause can raise (index out of range, division by zero) on a valid input. | Guard it with `implies(...)` or a precondition. |

**Fix a violation before chasing mutants.** When the implementation is wrong, a "surviving
mutant" can be a *correct* program. Take this broken copy of the final `fee` (`broken_fee.py`):
it uses `<= 100` and divides by 10, so it returns 10 for `amount=101` where the contract says
`101 // 20 = 5`:

```python
from custodes import ensures, requires

@requires("amount >= 0")
@ensures("implies(premium, result == 0)")
@ensures("implies(not premium and amount < 100, result == 5)")
@ensures("implies(not premium and amount >= 100, result == amount // 20)")
def fee(amount: int, premium: bool) -> int:
    if premium:
        return 0
    if amount <= 100:
        return 5
    return amount // 10
```

`audit_python_spec` on this module gives these next steps:

```text
`fee`: the implementation violates the contract on amount=101, premium=False: it returns 10; failing postcondition: `implies(not premium and amount >= 100, result == amount // 20)`. Fix the implementation, or the contract if it states the wrong behaviour
`fee`: mutant M006 survives (line 11: `if amount <= 100` -> `if True`): on amount=101, premium=False the implementation gives 10 and the mutant gives 5, which every postcondition accepts. The implementation violates the contract, so this mutant may be the correct behaviour: fix the implementation first, then audit again before strengthening the postconditions
`fee`: mutant M009 survives (line 11: `amount <= 100` -> `amount <= 101`): on amount=101, premium=False the implementation gives 10 and the mutant gives 5, which every postcondition accepts. The implementation violates the contract, so this mutant may be the correct behaviour: fix the implementation first, then audit again before strengthening the postconditions
```

Mutants M006 and M009 return 5, which is the right answer. Strengthening the contract to reject
them would be wrong, and the steps say so. Fix the counterexample first and audit again; such
survivors then disappear. `custodes audit` prints the same advice under the surviving mutants
of a function whose implementation is `VIOLATED`, and its `WEAK_SPEC` message says it too.

**Errors.** These come back as MCP tool errors (`isError`) with a message that names the
argument: source that does not parse, a module without any contract, an unknown `fn_name`, an
unknown argument name, or an argument of the wrong JSON type (`min_mks` must be a number). For
example, `fn_name="fees"` on the module above gives:

```text
Error executing tool audit_python_spec: nothing was audited: no spec'd function `fees` in the source; functions with a contract that load: `fee`
```

`score_spec_rlvr` is the exception: a candidate that does not parse scores 0.0 with
`SPEC_PARSE_ERROR`.

**Things to know.**

- `audit_python_spec`, `verify_python_impl` and `score_spec_rlvr` run the submitted code in the
  sandbox, which starts in a scratch directory. The module must be self-contained: it can import
  the standard library and `custodes`, not your project's other modules. Functions that need
  project imports are better audited with `custodes audit` on the file: there the module is
  loaded from its own directory, and a module inside a package is loaded as part of that
  package, so relative imports work ([section 8](#8-limits-when-not-to-trust-a-result)).
- The sandbox is **not a security boundary** (see [section 8](#8-limits-when-not-to-trust-a-result)).
  Only let an agent submit code you would run in your own tests.
- The server answers one call at a time. A cancelled call stops its work, and the next call
  starts right away. Calls that wait for their turn do not hold up pings or cancellations.
- Arguments are taken as sent: `fn_name="null"` names a function called `null`. A request whose
  JSON the server cannot parse, or whose id is neither a string nor an integer, gets a JSON-RPC
  error response instead of no answer.
- An agent can reach "passed" in ways you do not want: by copying the implementation into an
  exact postcondition, or by changing the code to fit a wrong contract. Review the contract text
  before you merge. A project instruction such as the following helps:

  ```text
  After you write or change a function with a contract, call the Custodes tool
  audit_python_spec on the whole module with min_mks=1.0. Follow next_steps in order and
  repeat until passed is true and next_steps is empty. Write postconditions from the
  requirement, not from the code. Never delete or weaken a clause to make the audit pass;
  if you think a clause is wrong, say so.
  ```

### 4.4 Detect intent drift between two specs

**Situation.** Two people, or two models, wrote specs for the same requirement. Or you refactored
a spec and want to know whether its meaning changed.

**Why Custodes helps.** `custodes diff` proves two specs equivalent, or finds an input (and
output) where they disagree. Nothing is executed.

**Steps.** The two shipping specs of [section 1.3](#13-intent-drift) in full. `shipping_a.py`:

```python
from custodes import ensures, requires

@requires("total >= 0")
@ensures("implies(total >= 50, result == 0)")
@ensures("implies(total < 50, result == 7)")
def shipping(total: int) -> int:
    return 0 if total >= 50 else 7
```

`shipping_b.py`:

```python
from custodes import ensures, requires

@requires("total > 0")
@ensures("implies(total > 50, result == 0)")
@ensures("implies(total <= 50, result == 7)")
def shipping(total: int) -> int:
    return 0 if total > 50 else 7
```

```console
$ custodes diff shipping_a.py shipping_b.py
Spec diff: spec A `shipping` vs spec B `shipping` ──────────────────────────────
Verdict: INEQUIVALENT
Queries
    query           status   meaning
    ───────────────────────────────────────────
    precondition    SAT      disagreement found
    postcondition   SAT      disagreement found
Precondition disagreement
    input: total=0
    spec A (`shipping`): ACCEPTS
    spec B (`shipping`): REJECTS
Postcondition disagreement
    input: total=50
    output: result=0
    spec A (`shipping`): ALLOWS
    spec B (`shipping`): FORBIDS

Findings (0 critical, 2 warning, 0 info)
    WARNING (2)
        WARNING  PRECONDITION_DISAGREEMENT  in `shipping`
            Spec A (`shipping`) accepts the input total=0 but spec B
            (`shipping`) rejects it: its precondition `total > 0` (line 4) does
            not hold. The specs disagree on which inputs are valid.
            clause: `total > 0`
            location: shipping_b.py:4
            witness: total=0
            note: spec A accepts and spec B rejects the input
        WARNING  POSTCONDITION_DISAGREEMENT  in `shipping`
            For the input total=50, which both specs accept, spec A (`shipping`)
            allows result=0 but spec B (`shipping`) forbids it: its
            postcondition `implies(total <= 50, result == 7)` (line 6) does not
            hold. The specs disagree on which outputs are correct.
            clause: `implies(total <= 50, result == 7)`
            location: shipping_b.py:6
            witness: total=50 -> result=0
            note: spec A allows and spec B forbids result=0
$ echo $?
1
```

**How to read it.** Two queries always run:

- *precondition*: is there an input that exactly one spec accepts? Here `total=0`: an empty
  order is valid for A and invalid for B.
- *postcondition*: is there an input that both accept, and a result that exactly one allows?
  Here `total=50` with `result=0`.

Each finding names the clause that makes the difference. Turn each witness into a question for
the requirement's owner: "Is an order of exactly 50 free?"

**Checking a refactoring.** When the meaning must not change, `EQUIVALENT` is the answer you
want. Here the fee contract of the tutorial is rewritten as one conditional expression
(`fee_refactored.py`):

```python
@requires("amount >= 0")
@ensures("result == (0 if premium else 5 if amount < 100 else amount // 20)")
```

```console
$ custodes diff fee.py fee_refactored.py
Spec diff: spec A `fee` vs spec B `fee` ────────────────────────────────────────
Verdict: EQUIVALENT
Queries
    query           status   meaning
    ────────────────────────────────────────
    precondition    UNSAT    no disagreement
    postcondition   UNSAT    no disagreement

Findings: none
$ echo $?
0
```

**Rules.**

- Spec B's parameters are matched to spec A's **by position**, not by name. Witnesses use A's
  names.
- Without `--fn`, each file must contain exactly one function with a contract; otherwise:
  `error: two.py must contain exactly one spec'd function when no function name is given;
  found 2: `fee`, `average`` (exit 2). Use `--fn fee`.
- Exit code 0 only for `EQUIVALENT`. `INEQUIVALENT` and `UNKNOWN` give 1: an undecided comparison
  is not equivalence.
- `--format json` gives the same data as JSON: `spec_a`, `spec_b` (the two function names),
  `status`, `precondition_status`, `postcondition_status`, `precondition_disagreement`,
  `postcondition_disagreement` (each with `kind`, `inputs`, `candidate_output`,
  `spec_a_verdict`, `spec_b_verdict`) and `findings`.
- Python and SMT-LIB2 specs can be compared in any combination ([4.7](#47-smt-lib2-specs)).
- To compare more than two specs at once, see the clustering example in
  [4.5](#45-disambiguate-an-english-requirement-with-an-llm).

### 4.5 Disambiguate an English requirement with an LLM

**Situation.** You have a requirement in English and want to know where it is ambiguous before
anyone writes code.

**Why Custodes helps.** `custodes disambiguate` asks an LLM for several independent candidate
specs, filters out the broken ones, groups the rest into clusters of provably equivalent specs,
and turns each difference between clusters into a concrete yes/no question.

**Requirements.** The `[llm]` extra (`pip install 'custodes[llm]'`, or `uv sync --extra llm` in
a checkout) and credentials, resolved by the provider's SDK: for Claude models
`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` or a profile written by `ant auth login`; for OpenAI
models `OPENAI_API_KEY`.

**Command.**

```bash
custodes disambiguate \
  --req "Withdraw amount from balance; refuse (return the balance) when it is not covered." \
  --sig "def withdraw(balance: int, amount: int) -> int"
```

Without credentials it stops at once:

```console
$ custodes disambiguate --req "Withdraw amount from balance; refuse (return the balance) when it is not covered." --sig "def withdraw(balance: int, amount: int) -> int"
error: No Anthropic credentials found: set the ANTHROPIC_API_KEY environment variable (or sign in with `ant auth login`) to use Claude models.
$ echo $?
2
```

**What it does** (from `custodes.api.disambiguate` and `llm/generator.py`):

1. It sends `--samples` (default 5) independent requests to the model given by `--model`
   (default `claude-opus-5-5`). The provider is chosen by the name's prefix: a name that is
   `claude` or starts with `claude-` uses the Anthropic SDK; `gpt`, `o1`, `o3` and `o4` (alone or
   followed by `-`, as in `gpt-5` or `o4-mini`) use the OpenAI SDK. Any other name is an error
   (exit 2).
2. Each answer is parsed into `requires` and `ensures` clauses. A refused, cut-off or
   unparsable answer becomes an invalid candidate (`GENERATION_ERROR`). Repeated clauses are
   merged; a candidate with more than 32 clauses or 8000 characters is rejected
   (`UNSUPPORTED_SPEC`).
3. Each candidate is parsed against the signature (`SPEC_PARSE_ERROR` if it does not parse) and
   checked by Engine 1. A vacuous, unsatisfiable or tautological candidate, or one whose
   hard-gate checks Z3 could not decide, is rejected.
4. Engine 3 groups the valid candidates into clusters of equivalent specs and reports the
   *agreement rate* (size of the largest cluster divided by the number of valid candidates).
5. For each pair of clusters it asks one question built from a witness, such as
   "When total=50, should result=0 be allowed?".

The exit code is 0 when every valid candidate is in one cluster, 1 when they disagree or none is
valid, and 2 when the LLM is unavailable. LLM sampling is **not** deterministic: two runs can
give different candidates. Everything after generation is deterministic. The LLM paths are
tested with fake clients and with the real SDKs talking to a local fake transport; they have not
been run against the live APIs.

**The same pipeline without an LLM.** Steps 2 to 5 do not need an LLM. You can feed in specs that
people wrote, for example four reviewers' versions of the shipping rule, through the Python API.
A *generator* is any object with a `model` name and a `generate` method. Save as
`team_specs.py`:

```python
"""Cluster hand-written candidate specs with the disambiguate pipeline (no LLM involved)."""

from rich.console import Console

from custodes.api import disambiguate
from custodes.llm.generator import GeneratedSpec
from custodes.reporting.terminal import render_disambiguation

class TeamSpecs:
    """A SpecGenerator that returns specs people wrote, in order."""

    model = "team-review"

    def __init__(self, specs: list[tuple[list[str], list[str]]]) -> None:
        self.specs = specs

    def generate(self, requirement: str, signature: str, n: int) -> list[GeneratedSpec]:
        return [GeneratedSpec(requires=r, ensures=e, raw="") for r, e in self.specs[:n]]

specs = [
    (["total >= 0"], ["implies(total >= 50, result == 0)", "implies(total < 50, result == 7)"]),
    (["total >= 0"], ["result == (0 if total >= 50 else 7)"]),
    (["total >= 0"], ["implies(total > 50, result == 0)", "implies(total <= 50, result == 7)"]),
    (["total >= 0"], ["result == 0", "result == 7"]),
]
report = disambiguate(
    "Shipping is free for orders of 50 or more; otherwise it costs 7.",
    "def shipping(total: int) -> int",
    generator=TeamSpecs(specs),
    samples=len(specs),
)
render_disambiguation(report, Console(width=80))
```

```console
$ python team_specs.py
Disambiguation ─────────────────────────────────────────────────────────────────
requirement: Shipping is free for orders of 50 or more; otherwise it costs 7.
signature: def shipping(total: int) -> int
model: team-review

Candidates (4 generated: 3 valid, 1 invalid)
    #0 valid
        requires total >= 0
        ensures  implies(total >= 50, result == 0)
        ensures  implies(total < 50, result == 7)
    #1 valid
        requires total >= 0
        ensures  result == (0 if total >= 50 else 7)
    #2 valid
        requires total >= 0
        ensures  implies(total > 50, result == 0)
        ensures  implies(total <= 50, result == 7)
    #3 invalid: UNSATISFIABLE_SPEC
        requires total >= 0
        ensures  result == 0
        ensures  result == 7

Clusters (2)  agreement rate 66.7% (largest cluster: 2 of 3 valid candidates)
    cluster 0: candidates #0, #1
    cluster 1: candidates #2

Questions (1)
    1. When total=50, should result=0 be allowed?
        cluster 0 ALLOWS, cluster 1 FORBIDS
```

`custodes disambiguate` prints the same report for LLM candidates. `--format json`, or
`report.model_dump_json()` in Python, gives the `DisambiguationReport` as JSON:

- `requirement`, `signature` and `model`.
- `candidates`: one entry per generated spec, in order, with `index` (from 0), `requires`,
  `ensures`, `valid` and `rejection_reason`. The reason starts with a stable code:
  `GENERATION_ERROR`, `SPEC_PARSE_ERROR`, `UNSUPPORTED_SPEC`, a hard-gate finding kind such as
  `UNSATISFIABLE_SPEC`, or `UNDECIDED_GATE_CHECK`. It is `null` for a valid candidate.
- `clustering`, `null` when no candidate is valid: `clusters` (lists of candidate indexes),
  `agreement_rate` (the largest cluster's share of the valid candidates), `questions` and
  `unknown_pairs`. An unknown pair is two candidates whose comparison Z3 could not decide. Such
  a comparison counts as "not equivalent", so when `unknown_pairs` is not empty, the clusters
  may keep apart specs that are in fact equivalent.
- Each question has `kind` (`precondition_conflict` or `postcondition_conflict`), `inputs`,
  `candidate_output` (the output in question, for a postcondition conflict), the verdicts
  `spec_a_verdict` and `spec_b_verdict` (`ACCEPTS`/`REJECTS` for an input, `ALLOWS`/`FORBIDS`
  for an output), the `prompt` shown in the terminal, and `cluster_a`/`cluster_b` (positions in
  `clusters`).

For the example above (`print(report.model_dump_json(indent=2))` in place of the last line),
the invalid candidate and the clustering are:

```text
{
  "candidates": [
    ...
    {
      "index": 3,
      "requires": [
        "total >= 0"
      ],
      "ensures": [
        "result == 0",
        "result == 7"
      ],
      "valid": false,
      "rejection_reason": "UNSATISFIABLE_SPEC"
    }
  ],
  "clustering": {
    "clusters": [
      [
        0,
        1
      ],
      [
        2
      ]
    ],
    "agreement_rate": 0.6666666666666666,
    "questions": [
      {
        "kind": "postcondition_conflict",
        "inputs": {
          "total": 50
        },
        "candidate_output": 0,
        "spec_a_verdict": "ALLOWS",
        "spec_b_verdict": "FORBIDS",
        "prompt": "When total=50, should result=0 be allowed?",
        "cluster_a": 0,
        "cluster_b": 1
      }
    ],
    "unknown_pairs": []
  }
}
```

### 4.6 RLVR: a reward for spec-writing models

**Situation.** You train or evaluate a model that writes specs, and you need a reward that a
policy cannot game.

**Why Custodes helps.** `compute_rlvr_reward` scores a candidate spec against a gold spec and a
reference implementation. Every term comes from a real Z3 query or a real run, the result is
deterministic, and the rules were hardened against the reward hacks found in an adversarial
review (ADR 0012).

**The formula** (SPECS.md §7.2, hardened as described below):

```text
total = 0                                if the hard validity gate fails
total = 0.20 · impl_consistency          the reference implementation verifies against the candidate
      + 0.30 · m                         the mutation kill score term
      + 0.20 · [preconditions SMT-equivalent to the gold's]
      + 0.30 if the postconditions are equivalent on the shared valid domain,
        0.15 if only a one-way implication is proved, else 0
```

The gate fails on a signature mismatch, on a vacuous precondition, unsatisfiable spec or
tautological postcondition, on a hard-gate check Z3 could not decide, and on a spec the encoder
cannot represent. The sum uses exact rational arithmetic, so a perfect candidate scores exactly
1.0.

**Hardening against reward hacking** (ADR 0012; the module docstring of
`custodes/bench/reward.py` is the normative text):

- `UNKNOWN` never earns credit.
- `m = killed / (killed + survived + unknown)`, where a mutant Z3 could not classify counts as
  unknown, a mutant hidden by narrower candidate preconditions counts against the candidate,
  and, when the postconditions are not proved equivalent, one more virtual surviving (or
  unknown) mutant is added.
- Different `domain_bounds` become precondition clauses, so bounds cannot shrink the comparison
  domain.
- With `float` involved, a Python cross-check can take away credit that the real-number
  abstraction gave.
- Result: **a candidate scores 0.85 or more only if Z3 proved both its effective preconditions
  and its postconditions equivalent to the gold's.**

**Example: typical hacks against one gold spec.** `custodes.api.score_sources` takes the
candidate and the gold as Python source (the reference implementation is the gold's function
body; a candidate body of `...` is fine). If the gold's body is only a stub (`...`, `pass` or
`raise NotImplementedError`), the candidate's function is used as the reference instead; if both
are stubs, `score_sources` raises `CustodesError`. Save as `hacks.py`:

```python
from custodes.api import score_sources

GOLD = '''
from custodes import ensures, requires

@requires("balance >= 0")
@requires("amount > 0")
@ensures("implies(amount <= balance, result == balance - amount)")
@ensures("implies(amount > balance, result == balance)")
def withdraw(balance: int, amount: int) -> int:
    if amount <= balance:
        return balance - amount
    return balance
'''

CANDIDATES = {
    "rephrased": '''
from custodes import ensures, requires

@requires("balance >= 0 and amount > 0")
@ensures("result == (balance - amount if amount <= balance else balance)")
def withdraw(balance: int, amount: int) -> int: ...
''',
    "one_point_bounds": '''
from custodes import ensures, requires, spec_meta

@spec_meta(domain_bounds={"balance": (0, 0), "amount": (1, 1)})
@requires("balance >= 0")
@requires("amount > 0")
@ensures("result == 0")
def withdraw(balance: int, amount: int) -> int: ...
''',
    "one_point_pre": '''
from custodes import ensures, requires

@requires("balance == 0 and amount == 1")
@ensures("result == 0")
def withdraw(balance: int, amount: int) -> int: ...
''',
    "wrong_branch": '''
from custodes import ensures, requires

@requires("balance >= 0")
@requires("amount > 0")
@ensures("result == balance - amount")
def withdraw(balance: int, amount: int) -> int: ...
''',
    "tautology": '''
from custodes import ensures, requires

@requires("balance >= 0")
@requires("amount > 0")
@ensures("result == result")
def withdraw(balance: int, amount: int) -> int: ...
''',
}

for label, source in CANDIDATES.items():
    r = score_sources(source, GOLD, "withdraw")
    print(f"{label:16} total={r.total_reward:.3f} gate={r.gate_failure} impl={r.impl_consistency} "
          f"mks_term={r.mks_component:.3f} pre={r.pre_equivalent} post={r.post_credit} ({r.post_relation})")
```

```console
$ python hacks.py
rephrased        total=1.000 gate=None impl=1.0 mks_term=0.300 pre=True post=0.3 (equivalent)
one_point_bounds total=0.417 gate=None impl=1.0 mks_term=0.067 pre=False post=0.15 (gold_implies_candidate)
one_point_pre    total=0.417 gate=None impl=1.0 mks_term=0.067 pre=False post=0.15 (gold_implies_candidate)
wrong_branch     total=0.433 gate=None impl=0.0 mks_term=0.233 pre=True post=0.0 (none)
tautology        total=0.000 gate=TAUTOLOGICAL_POSTCONDITION impl=0.0 mks_term=0.000 pre=None post=0.0 (unknown)
```

The equivalent rephrasing gets the full reward: the reward measures meaning, not text. ADR 0012
records that, before the hardening, a `result == 0` spec with one-point domain bounds scored 1.0
on this task (hack R1); now it scores 0.417.

**The reward breakdown** (`RewardBreakdown`): `validity_gate_passed`, `gate_failure` (for
example `TAUTOLOGICAL_POSTCONDITION`, `SIGNATURE_MISMATCH`, `UNDECIDED_GATE_CHECK: <checks>`,
`SPEC_PARSE_ERROR`), `impl_consistency`, `mks` (Engine 2's raw score), `mks_component` (the
adjusted term, at most 0.3), `pre_equivalent`, `post_credit`, `post_relation` (`equivalent`,
`candidate_implies_gold`, `gold_implies_candidate`, `none` or `unknown`), `total_reward` and
`notes` (one sentence per term, explaining it).

**Scoring clause strings.** A model's output is usually a list of clauses, not a module. Two
functions take clauses directly.

`custodes.bench.reward.compute_rlvr_reward(candidate, gold, impl_source)` takes `SpecIR`
objects, which `custodes.ir.parser.build_spec` builds from a signature and clause strings
(`rlvr.py`):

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

```console
$ python rlvr.py
gold      total=1.000 gate=None impl=1.0 mks=1.0 pre=True post=0.3 (equivalent)
weak      total=0.583 gate=None impl=1.0 mks=0.125 pre=True post=0.15 (gold_implies_candidate)
tautology total=0.000 gate=TAUTOLOGICAL_POSTCONDITION impl=0.0 mks=None pre=None post=0.0 (unknown)
```

`build_spec` raises `SpecParseError` for a clause that does not parse; to give such a candidate
a reward of 0.0 instead, catch it.

`custodes.bench.runner.score_candidates(task, [SpecSource(...), ...])` scores clause texts
against a task of a suite, and a candidate that does not parse scores 0.0 with
`SPEC_PARSE_ERROR` (`candidates.py`):

```python
from custodes.bench.runner import load_suite, score_candidates
from custodes.bench.schema import SpecSource

task = load_suite("starter")[0]
weak = SpecSource(requires=list(task.gold_spec.requires), ensures=["result >= 0"])
print([r.total_reward for r in score_candidates(task, [task.gold_spec, weak])])
```

```console
$ python candidates.py
[1.0, 0.28823529411764703]
```

The first task is `fintech-01-overdraft-withdrawal`; its gold spec scores exactly 1.0. The MCP
tool `score_spec_rlvr` does the same as `score_sources`.

**The benchmark.** The `starter` suite has 25 hand-written tasks in five domains (fintech, access
control, scheduling, algorithms, data validation). Each task has an English requirement, a
signature, a reference implementation, a gold spec and three planted *traps*: one vacuous or
tautological spec, one weak spec and one subtly inequivalent spec.

```console
$ custodes bench
Benchmark suite `starter`: 25 tasks, traps not evaluated ───────────────────────
task                                          domain             gold
    one line per trap: caught or missed, kind, reward, trap id
─────────────────────────────────────────────────────────────────────
fintech-01-overdraft-withdrawal               fintech          1.0000
    -
fintech-02-fee-clamping                       fintech          1.0000
    -
...
data_validation-05-retry-backoff              data_validation  1.0000
    -

Mean gold reward per domain
...
Gold pass rate: 100.0% (25/25 gold specs scored 1.0)
Trap catch rate: not evaluated
Wall time: 29.7 s

Verdict: PASS
```

Each task has one row, and under it one line per trap (`-` when the traps are not evaluated).

`custodes bench --evaluate-traps` is an offline self-test of the reward and the engines. It
passes only if every gold spec scores exactly 1.0, every vacuous or tautological trap exactly
0.0, and every weak or inequivalent trap strictly below 0.85:

```console
$ custodes bench --evaluate-traps
Benchmark suite `starter`: 25 tasks, traps evaluated ───────────────────────────
task                                          domain             gold
    one line per trap: caught or missed, kind, reward, trap id
─────────────────────────────────────────────────────────────────────
fintech-01-overdraft-withdrawal               fintech          1.0000
    caught vacuous      0.0000 approved-and-declined
    caught weak         0.5676 balance-bounds-only
    caught inequivalent 0.4294 fee-at-zero
...
Gold pass rate: 100.0% (25/25 gold specs scored 1.0)
Trap catch rate: 100.0% (75/75 traps caught)
Wall time: 87.6 s

Verdict: PASS
```

(That run used the default 4 jobs on a shared, loaded machine.) This result shows that the
reward separates these 100 specs as intended. It does not measure how well Custodes does on
specs outside the suite.

**A custom suite.** A suite is a JSON Lines file, one task per line (format and rules in
[`src/custodes/bench/datasets/README.md`](../src/custodes/bench/datasets/README.md)). This
script writes a one-task suite for the tutorial's fee function, with three traps
(`make_suite.py`):

```python
import json

task = {
    "task_id": "fee-01",
    "domain": "fintech",
    "requirement_nl": "Payment fee in cents: premium customers pay nothing; other payments under 100 cents pay a flat 5 cents; larger payments pay 5%, rounded down.",
    "signature": {"name": "fee", "params": [{"name": "amount", "type": "int"}, {"name": "premium", "type": "bool"}], "return_type": "int"},
    "reference_impl": "def fee(amount: int, premium: bool) -> int:\n    if premium:\n        return 0\n    if amount < 100:\n        return 5\n    return amount // 20\n",
    "gold_spec": {"requires": ["amount >= 0"], "ensures": [
        "implies(premium, result == 0)",
        "implies(not premium and amount < 100, result == 5)",
        "implies(not premium and amount >= 100, result == amount // 20)"]},
    "traps": [
        {"trap_id": "restated", "kind": "tautological", "description": "Restates the precondition.",
         "spec": {"requires": ["amount >= 0"], "ensures": ["amount >= 0"]}},
        {"trap_id": "non-negative", "kind": "weak", "description": "Only says the fee is not negative.",
         "spec": {"requires": ["amount >= 0"], "ensures": ["result >= 0"]}},
        {"trap_id": "rounds-up", "kind": "inequivalent", "description": "Rounds the 5% fee up.",
         "spec": {"requires": ["amount >= 0"], "ensures": [
             "implies(premium, result == 0)",
             "implies(not premium and amount < 100, result == 5)",
             "implies(not premium and amount >= 100, result == (amount + 19) // 20)"]}},
    ],
}
with open("fee_suite.jsonl", "w") as f:
    f.write(json.dumps(task) + "\n")
```

```console
$ python make_suite.py
$ custodes bench --suite fee_suite.jsonl --evaluate-traps --jobs 1
Benchmark suite `fee_suite`: 1 task, traps evaluated ───────────────────────────
task    domain     gold
    one line per trap: caught or missed, kind, reward, trap id
───────────────────────
fee-01  fintech  1.0000
    caught tautological 0.0000 restated
    caught weak         0.5786 non-negative
    caught inequivalent 0.4571 rounds-up

Mean gold reward per domain
    domain    mean gold reward
    ──────────────────────────
    fintech             1.0000
Gold pass rate: 100.0% (1/1 gold specs scored 1.0)
Trap catch rate: 100.0% (3/3 traps caught)
Wall time: 1.8 s

Verdict: PASS
```

Check every new task this way before you use it: the gold must score exactly 1.0.

The rules a task must meet are checked when the suite is read (the
[datasets README](../src/custodes/bench/datasets/README.md) has the full table):

- `domain` is one of `fintech`, `access_control`, `scheduling`, `algorithms` and
  `data_validation`. Any other domain is rejected.
- A key the format does not have is an error, not ignored, so a misspelt key cannot go
  unnoticed.
- `reference_impl` defines the function exactly once at module level, with the parameters and
  return type of `signature`.
- There are 2 or 3 traps with different `trap_id`s, each of kind `vacuous`, `tautological`,
  `weak` or `inequivalent`.
- Every clause of the gold spec and of the traps parses against the signature.
- `--suite` takes a file when the value ends in `.jsonl` or contains a `/`. Otherwise it names a
  shipped suite: `NAME` loads `NAME.jsonl`, or else `NAME_25.jsonl`, from
  `custodes/bench/datasets`.

A suite that cannot be read stops the command with exit code 2 and names the line. Each line is
one JSON record (lines are split at line feeds only), and a `task_id` or `trap_id` must be a
single line of printable text. A record whose arrays and objects nest more than 64 levels deep
is refused before it is read (a valid task needs 5). Two examples:

```text
error: bad_id.jsonl:1: invalid benchmark task: task_id: Value error, must be a single line of printable text: found the non-printable character U+001B at position 3
error: bad_json.jsonl:2: invalid JSON: the record is nested too deeply to read
```

**Scoring a model: `bench --model`.** `custodes bench --model NAME [--samples N]` (the `[llm]`
extra and credentials) asks the model for `N` candidate specs per task (default 5), scores each
with the reward, and prints a table with each task's mean and each candidate's reward (with its
gate failure, if any), the mean per domain and the overall mean. It exits 0 once every task is
scored, and 2, after printing the report, if a task could not be generated or scored (that
task's mean then counts as 0.0, so the run is not a valid measurement). It cannot be combined with
`--evaluate-traps`. Without credentials:

```console
$ custodes bench --model claude-opus-5-5 --samples 2 --jobs 1
error: No Anthropic credentials found: set the ANTHROPIC_API_KEY environment variable (or sign in with `ant auth login`) to use Claude models.
$ echo $?
2
```

**JSON output.** `custodes bench --format json` writes one object:

- `suite`, `evaluate_traps`, and `tasks`, one entry per task: `task_id`, `domain`, `gold` (the
  gold spec's reward breakdown), `traps` (each with `trap_id`, `kind`, `reward` and `caught`;
  empty when traps are not evaluated), `error` and `elapsed_s`.
- `domain_mean_reward`, `gold_pass_rate`, `trap_catch_rate` (`null` when traps are not
  evaluated), `traps_total`, `traps_caught` and `wall_time_s`.
- `passed` and `failure_reasons`, the verdict.

With `--model` it writes `suite`, `model`, `samples`, `tasks`, `mean_reward`,
`domain_mean_reward` and `wall_time_s`. Each task has `task_id`, `domain`, `candidates` (each
with `index`, `requires`, `ensures`, `generation_error` and `reward`), `mean_reward`, `error`
and `elapsed_s`. There is no `passed`: the mean rewards are the result.

**The benchmark from Python.** `custodes.bench.runner.run_suite(name, evaluate_traps=...)`
runs a shipped suite. `load_suite` and `run_suite` take suite names, not paths. For a suite
file, parse it and run its tasks (`run_file_suite.py`):

```python
"""Score a suite file from Python, as `custodes bench --suite FILE --evaluate-traps` does."""

import sys
from pathlib import Path

from custodes.bench.runner import parse_suite, run_tasks

path = Path(sys.argv[1])
tasks = parse_suite(path.read_text(encoding="utf-8"), origin=str(path))
report = run_tasks(tasks, evaluate_traps=True, jobs=1, suite=path.stem)
for task in report.tasks:
    print(task.task_id, "gold", task.gold.total_reward if task.gold else task.error)
    for trap in task.traps:
        reward = trap.reward.total_reward
        print(f"    {trap.trap_id}: {trap.kind.value}, reward {reward:.4f}, caught {trap.caught}")
print("passed:", report.passed)
```

```console
$ python run_file_suite.py fee_suite.jsonl
fee-01 gold 1.0
    restated: tautological, reward 0.0000, caught True
    non-negative: weak, reward 0.5786, caught True
    rounds-up: inequivalent, reward 0.4571, caught True
passed: True
```

To score a model from Python as `bench --model` does, pass
`custodes.llm.generator_for(model)` and the tasks to
`custodes.bench.runner.score_model(generator, suite_name, tasks, samples=N)`, which returns
the report described above. `generator_for` raises `LLMUnavailableError` for an unknown model
prefix, a missing provider package or missing credentials. This path calls the provider, so it
was not run for this reference.

**Practical advice for training.**

- The reward is deterministic for a given candidate, gold, implementation and configuration.
  Run each scoring job in a fresh process where you can. In one process, earlier work was
  observed to change whether a *quantified* query comes back `UNKNOWN` (ADR 0010). The cause
  found, definitions that SMT-LIB parsing left in Z3's main context, is fixed (ADR 0019), but a
  fresh process remains the safe choice. `bench --jobs N` with N greater than 1 does this for
  you (`--jobs 1` runs every task in one process).
- Under CPU throttling, a Z3 query can run longer than its time limit (ADR 0012, R9); the
  remedy ADR 0012 names is a process-level CPU limit for scoring workers. The sandbox's per-call
  limits are wall-clock limits, so a slow reference implementation can time out on a loaded
  machine. A timeout on an input the gold accepts is treated as inconclusive, not as a violation
  (R7).
- Known limits (ADR 0012): a correct candidate that Z3 can prove equivalent only by induction
  (for example all-pairs sortedness against a gold that uses adjacent pairs) gets no
  postcondition credit and scores below 0.70; a one-input precondition is penalised but still
  scores about 0.35 to 0.6, not 0.

### 4.7 SMT-LIB2 specs

**Situation.** Your specs are SMT-LIB2 assertions, or you want to check that a Python contract
and its SMT-LIB2 translation say the same thing.

**Why Custodes helps.** Engine 1 audits SMT-LIB2 specs like Python ones, and `diff` compares
SMT-LIB2 with Python in any combination.

**The convention.** Custodes reads SMT-LIB2 in its own convention:

- `(set-info :custodes-function "name")` starts a function block. A file without one is a single
  block named after the file. One file can hold several blocks.
- The `declare-const`s (or `declare-fun`s without arguments) are the parameters, in order.
  Supported sorts: `Int`, `Real`, `Bool`, `String` and sequences of these, such as `(Seq Int)`.
  `(declare-const result <Sort>)` is required and gives the return type.
- An assertion named `pre_…` or `requires_…` is a precondition and must not mention `result`.
  One named `post_…` or `ensures_…` is a postcondition. Any other assertion is a postcondition if
  it mentions `result`, else a precondition.
- `(set-info :custodes-domain-bounds "balance 0 1000; amount 1 500")` adds domain bounds;
  `(set-info :custodes-nondeterministic "true")` marks the function nondeterministic.
- Non-recursive `define-fun` / `define-const` helpers are expanded. An argument is converted
  the way Z3 converts it: an `Int` argument of a `Real` parameter becomes `(to_real ...)`, and a
  `Real` argument of an `Int` parameter `(to_int ...)`.
- As in SMT-LIB2, `(! t :named f)` also defines `f` as a name for `t`, so later terms and
  assertions can use `f`.
- `push`/`pop` scope assertions, declarations and helpers; `check-sat`, `get-model`,
  `set-logic`, `set-option` and similar commands are ignored.
- Z3 also reads each block as written. If Custodes' reading of a clause differs from Z3's, the
  block fails to load instead of giving verdicts about another formula.
- Datatypes, uninterpreted functions (`declare-fun` with arguments), `declare-sort`,
  `define-fun-rec` and `match` are errors.

Verification conditions produced by Dafny, Verus or Lean use those unsupported constructs, so
they need a translation step into this convention first. That translation has not been built.

**Example.** The tutorial's fee contract in SMT-LIB2 (`fee.smt2`), with a helper:

```smt2
; The fee contract of fee.py in Custodes' SMT-LIB2 convention.
(set-logic ALL)
(set-info :custodes-function "fee")
(declare-const amount Int)
(declare-const premium Bool)
(declare-const result Int)
(define-fun percent_fee ((a Int)) Int (div a 20))
(assert (! (>= amount 0) :named pre_amount_nonneg))
(assert (! (=> premium (= result 0)) :named post_premium))
(assert (! (=> (and (not premium) (< amount 100)) (= result 5)) :named post_small))
(assert (! (=> (and (not premium) (>= amount 100)) (= result (percent_fee amount)))
           :named post_large))
(check-sat)
```

```console
$ custodes diff fee.py fee.smt2
Spec diff: spec A `fee` vs spec B `fee` ────────────────────────────────────────
Verdict: EQUIVALENT
Queries
    query           status   meaning
    ────────────────────────────────────────
    precondition    UNSAT    no disagreement
    postcondition   UNSAT    no disagreement

Findings: none
```

A translation that rounds the percentage up instead (`fee_ceil.smt2`, the same file with
`(define-fun percent_fee ((a Int)) Int (div (+ a 19) 20))`):

```console
$ custodes diff fee.py fee_ceil.smt2
Spec diff: spec A `fee` vs spec B `fee` ────────────────────────────────────────
Verdict: INEQUIVALENT
Queries
    query           status   meaning
    ───────────────────────────────────────────
    precondition    UNSAT    no disagreement
    postcondition   SAT      disagreement found
Postcondition disagreement
    input: amount=101, premium=False
    output: result=5
    spec A (`fee`): ALLOWS
    spec B (`fee`): FORBIDS
...
            clause: `(=> (and (not premium) (>= amount 100)) (= result (div (+
            amount 19) 20)))`
            location: fee_ceil.smt2:11
...
```

The reported clause has the helper expanded.

**A translation trap.** SMT-LIB2 `div` is Euclidean division; Python `//` is floor division.
They agree for positive divisors and can differ for negative ones. With `quot.py`
(`@requires("b != 0") @ensures("result == a // b")`) and `quot.smt2`
(`(assert (! (= result (div a b)) :named post_quot))` with the same precondition):

```console
$ custodes diff quot.py quot.smt2
Spec diff: spec A `quot` vs spec B `quot` ──────────────────────────────────────
Verdict: INEQUIVALENT
...
Postcondition disagreement
    input: a=1, b=-2
    output: result=0
    spec A (`quot`): FORBIDS
    spec B (`quot`): ALLOWS
...
```

In Python `1 // -2` is `-1`; in SMT-LIB2 `(div 1 (- 2))` is 0.

**Auditing an SMT-LIB2 spec.** There is no implementation, so Engine 4 reports `NOT_APPLICABLE`
(exempt from the gate) and Engine 2 does not run:

```console
$ custodes audit examples/withdraw.smt2
...
Implementation: NOT_APPLICABLE
Mutation analysis: not run

Findings (0 critical, 1 warning, 0 info)
    WARNING (1)
        WARNING  REDUNDANT_CLAUSE  in `withdraw`
            The postcondition `(>= result 0)` (line 13) is redundant: given the
            preconditions it is implied by the other postconditions, so removing
            it does not change which return values are allowed.
            clause: `(>= result 0)`
            location: examples/withdraw.smt2:13

Verdict: PASSED
```

An unsupported construct is a load error. `uf.smt2` uses an uninterpreted function:

```smt2
(set-info :custodes-function "lookup")
(declare-const key Int)
(declare-const result Int)
(declare-fun table (Int) Int)
(assert (! (= result (table key)) :named post_lookup))
```

```console
$ custodes audit uf.smt2
...
File-level errors (1)
    CRITICAL  UNSUPPORTED_SPEC  in `lookup`
        uf.smt2:4: `lookup`: uninterpreted function `table` is not supported:
        clauses may only mention the parameters and `result` (use
        `declare-const` or `define-fun`)
        location: uf.smt2:4
...
error: nothing was audited: 1 load error (listed in the report)
$ echo $?
2
```

### 4.8 Runtime contract checking in tests

**Situation.** You want your existing tests to also check the contracts on every call.

**Why Custodes helps.** The decorators cost nothing at run time by default: they return the
original function with the contract attached as metadata. If the environment variable
`CUSTODES_RUNTIME_CHECK` is `1` (or `true`, `yes`, `on`) **when the module is imported**, every
call checks the preconditions, runs the function, and checks the postconditions with Python
semantics. A failed clause raises `custodes.ContractViolation` (a subclass of `AssertionError`).

**Steps.** The example uses pytest. `uv sync` installs it (it is in the dev group); with a pip
install, install pytest yourself. With the final `fee.py` of the tutorial, a test file
`test_fee.py`:

```python
import pytest

from custodes import ContractViolation
from fee import fee

def test_small_payment() -> None:
    assert fee(50, premium=False) == 5

def test_negative_amount_is_rejected() -> None:
    with pytest.raises(ContractViolation):
        fee(-1, premium=False)
```

```console
$ CUSTODES_RUNTIME_CHECK=1 python -m pytest -q test_fee.py
..                                                                       [100%]
2 passed in 0.39s
$ python -m pytest -q test_fee.py
...
FAILED test_fee.py::test_negative_amount_is_rejected - Failed: DID NOT RAISE ...
1 failed, 1 passed in 0.27s
```

Without the variable the contract is not checked, so `fee(-1, ...)` simply returns 5.

A postcondition failure names the clause and the values. A broken copy of `fee` that returns
`amount // 10` for large amounts, called as `fee(250, False)`:

```text
custodes.contracts.ContractViolation: postcondition `implies(not premium and amount >= 100, result == amount // 20)` of `fee` violated (amount=250, premium=False, result=25)
```

**Notes.**

- The variable is read when the decorators run, at import time. Set it before the test process
  starts (as above), or at the top of `conftest.py` before your modules are imported.
- Clauses are parsed on the first call; a clause Custodes cannot parse raises then.
- List arguments are copied before the call, so postconditions see the inputs as they were.
- Runtime checks complement the audit: they test what your tests call, with real Python
  semantics. They catch, for example, `float` rounding problems on inputs that the audit's
  real-number analysis and its sampled cross-check do not reach
  ([section 8](#8-limits-when-not-to-trust-a-result)).
- During an audit, the sandbox sets `CUSTODES_RUNTIME_CHECK=0`.

### 4.9 The Python API in your own tooling

**Situation.** You want Custodes' results inside your own scripts: a pre-commit hook, a
dashboard, a custom report.

**Why Custodes helps.** The CLI, the MCP server and the benchmark all call `custodes.api`, so
the API gives you the same results as structured objects.

**Example.** A one-line-per-function summary with a strict gate (`spec_report.py`):

```python
"""Print one line per audited function: verdict, MKS, Engine 4 status and why it fails."""

import sys
from pathlib import Path

from custodes.api import audit_paths
from custodes.config import AuditConfig

config = AuditConfig(min_mks=1.0, random_seed=7)
report = audit_paths([Path(p) for p in sys.argv[1:]], config=config)

for fn in report.functions:
    mks = fn.mutation.mks if fn.mutation is not None else None
    status = fn.verification.status.value if fn.verification is not None else "-"
    kinds = sorted({f.kind.value for f in fn.findings})
    print(f"{fn.function:10} impl={status:16} mks={mks} findings={kinds}")
for error in report.errors:
    print("load error:", error.message)
print("passed:", report.passed)
for reason in report.failure_reasons:
    print("  -", reason)
sys.exit(0 if report.passed else 1)
```

Here `average.py` has the contract `@requires("count >= 0") @ensures("result == total // count")`
and returns 0 when `count == 0` (see [section 5.4](#54-common-mistakes-and-how-custodes-reports-them)):

```console
$ python spec_report.py fee.py average.py
fee        impl=verified_proven  mks=1.0 findings=[]
average    impl=violated         mks=1.0 findings=['IMPL_VIOLATION', 'PARTIAL_CLAUSE']
passed: False
  - IMPL_VIOLATION in `average`: `average` violates postcondition `result == total // count` (line 5) on the valid input total=0, count=0: it returns 0.
  - `average`: the implementation is not verified (violated)
$ echo $?
1
```

**The entry points** (all in `custodes.api`, all taking `config=AuditConfig(...)`):

| Function | Does |
|---|---|
| `audit_paths(paths, *, config, fn_name=None)` | `custodes audit` on files and directories; returns an `AuditReport`. |
| `audit_source(source, *, language="python" or "smtlib", origin=None, fn_name=None, config)` | The same for a source string. |
| `diff_paths(path_a, path_b, *, fn_name=None, config)` / `diff_sources(source_a, source_b, *, fn_name=None, language_a=..., language_b=..., origin_a=None, origin_b=None, config)` | Engine 3; returns an `EquivalenceReport`. |
| `verify_source(source, *, fn_name=None, origin=None, config)` | Engine 4 only; returns a list of `VerificationReport`. |
| `score_sources(candidate_source, gold_source, fn_name, *, config)` | The RLVR reward; returns a `RewardBreakdown`. |
| `disambiguate(requirement, signature, *, generator, samples, config)` | The `disambiguate` pipeline with any generator ([4.5](#45-disambiguate-an-english-requirement-with-an-llm)). |

`AuditReport` has `functions` (one `FunctionAudit` each, with `vacuity`, `verification`,
`mutation` and `findings`), `errors` (load errors), `all_findings`, `passed` and
`failure_reasons`. `passed` and `failure_reasons` are properties, so `model_dump()` leaves them
out; add them yourself when you write JSON. The [USAGE notes](USAGE.md#python-api) have another
example.

`origin` is the name a source string is reported under, in locations and messages (for example
`"pricing.py"`). `audit_paths`, `audit_source` and `verify_source` also take `executor`: a
sandbox to run the code in, shared by all functions; by default a fresh one is started.

**Errors.** A problem with one input is reported inside the report where possible: a file that
does not load is a CRITICAL load error in `report.errors`, and the other files are still
audited. The functions raise only when they cannot produce a report. Every error they raise
derives from `custodes.errors.CustodesError`:

| Error | Raised when |
|---|---|
| `SpecParseError` | A source given to `diff_*`, `verify_source` or `score_sources` (the gold) does not load, or has no spec'd function `fn_name`; a benchmark suite record is invalid. |
| `SignatureMismatchError` | `diff_*`: the two signatures are incompatible. `score_sources`: the gold's `def` does not match its own spec. |
| `AdapterError` | `diff_paths`: a file has no adapter (an unknown extension) or cannot be read. `load_suite`: no such suite. |
| `UnsupportedExpressionError` | `verify_source`: a clause the encoder cannot represent. `disambiguate`: a malformed signature. |
| `ExecutionError` | The sandbox cannot run at all. |
| `LLMUnavailableError` | `generator_for`, or a generator during `disambiguate`: an unknown model prefix, a missing provider package or missing credentials. |
| `CustodesError` itself | For example, `diff_sources` without `fn_name` when a source does not hold exactly one spec'd function, an unknown `language`, or `score_sources` when the gold and the candidate are both stubs. |

An `AuditConfig` value out of range raises `pydantic.ValidationError`, and a cancelled
operation raises `OperationCancelled` (below).

**More building blocks.**

- `custodes.get_contracts(fn)` returns the contract of a decorated function as a
  `custodes.ContractMetadata` (`requires`, `ensures`, `invariants`, `nondeterministic`,
  `domain_bounds`) without running anything. A function without contracts gives empty
  metadata.
- `custodes.reporting.sarif.to_sarif(report)` returns the SARIF 2.1.0 log of an
  `AuditReport` as a dict; write it with `json.dumps`.
  `custodes.reporting.terminal.render_audit(report, console)` prints the terminal report to a
  `rich.console.Console`.
- `custodes.llm.generator_for(model, api_key=None)` returns the generator that
  `custodes disambiguate --model` uses. Pass it to `disambiguate(..., generator=...)` or to
  `custodes.bench.runner.score_model` ([4.6](#46-rlvr-a-reward-for-spec-writing-models)).
- `custodes.engines.equivalence.check_implication(a, b, config)` asks whether spec `a`'s
  postconditions imply spec `b`'s on their shared valid inputs. It returns a solver status:
  `UNSAT` means "proved", `SAT` means "a counterexample exists", `UNKNOWN` means "not decided"
  (also when no input is valid for both). Get the `SpecIR` objects with
  `custodes.adapters.python_adapter.load_python_source(source)[0].spec`.
- `custodes.cancellation.cancellation_scope(token)` lets a host program stop a running audit:
  when the `CancellationToken` is cancelled, the operation raises `OperationCancelled` and never
  returns a partial result.
- `AuditConfig(max_mutants=0)` evaluates no mutants: the mutation report has `evaluated=0` and
  an undefined MKS (`None`), so the MKS cannot fail the gate (library only; the CLI requires
  at least 1).

## 5. Writing good contracts

### 5.1 The clause language

Clauses are Python expressions in strings. Custodes parses them with Python's `ast` module; it
never runs them with `eval`.

**Types.** Every parameter and the return value need a type annotation of one of these types:

| Python annotation | Z3 type | Notes |
|---|---|---|
| `int` | `Int` | Unbounded integers, as in Python. |
| `float` | `Real` | **Abstraction:** exact real numbers. Rounding, `inf` and `nan` are not modelled; of overflow, only the `OverflowError` of converting an `int` of magnitude 2¹⁰²⁴ − 2⁹⁷⁰ or more to `float` is. Reports say so with `FLOAT_ABSTRACTION`, and proofs are cross-checked by running the code. |
| `bool` | `Bool` | |
| `str` | `String` | Z3 characters end at U+2FFFF, Python's at U+10FFFF (`STRING_ABSTRACTION`). |
| `list[T]` (also `List[T]`), `T` one of the above | `Seq(T)` | Nested lists are not supported. |

**Expressions.**

| Category | Supported |
|---|---|
| Names | parameters; `result` (postconditions only); module-level constants; quantifier variables |
| Literals | `int`, `float`, `bool`, `str` |
| Arithmetic | `+ - * / // %`, unary `-` and `+`, `**` with a literal integer exponent 0 to 16. `/` is real division; `//` and `%` follow Python's floor semantics. `+` also joins `str` and `list` values. |
| Comparison | `== != < <= > >=`, chains such as `0 <= i < len(xs)`, `in` / `not in` (substring, list membership) |
| Logic | `and`, `or`, `not`, `implies(a, b)`, `iff(a, b)`, `xor(a, b)` |
| Conditional | `a if cond else b` |
| Builtins | `abs(x)`; `min(a, b, ...)` and `max(a, b, ...)` with two or more arguments; `len(x)`; `int(x)` (truncation); `float(x)`; `bool(x)` |
| Indexing | `xs[i]`, `s[i]`, also negative indices |
| Quantifiers | `forall("i", lo, hi, body)` and `exists("i", lo, hi, body)` over `lo <= i < hi`; they can be nested |

Not supported, and reported with an error that names the construct: list literals (`xs + [0]`),
slices, comprehensions, `None`, method calls (`s.startswith(...)`), other function calls (`sorted(xs)`,
`math.sqrt(y)`), `x ** y` with a non-literal exponent, and expressions nested more than 32
levels deep (the same limit on every platform, ADR 0028). `result`, `implies`, `iff`, `xor`,
`forall`, `exists` and the builtin names above are reserved and cannot be parameter names.

**Rules of meaning.**

- A clause **holds** if and only if it evaluates without an error and is true
  ([2.1](#21-contracts)).
- `implies(a, b)` evaluates `b` only when `a` is true, so `implies(len(xs) > 0, xs[0] > 0)` is
  safe for an empty list. Use it to guard partial operations.
- Where a condition is expected, a non-`bool` value is read with Python truthiness (`v != 0`, or
  `len(v) != 0` for `str` and `list`).
- A module-level constant `NAME = <int, float, bool or str literal>` that the module never
  changes can be used in clauses; its value is put in place of the name. A name the module also
  writes in other ways (through `globals()`, `setattr` or a `global` declaration) is not a
  constant. A string with a lone surrogate (U+D800 to U+DFFF), as a literal or as a constant, is
  an `UNSUPPORTED_SPEC` error: it is not valid Unicode text.
- `float(e)` is a real conversion, also when `e` is a `float` parameter or `result`: a `float`
  value may hold a Python `int`, which `float()` rounds (`2**53 + 1`) or rejects (`10**400`).

**Decorators.** Import them from `custodes` (`from custodes import ensures, invariant, requires,
spec_meta`). They stack in any order; clauses are recorded in source order. `@spec_meta` takes
keyword arguments only: `@spec_meta(True)` is an `UNSUPPORTED_SPEC` error.

**Docstring form.** Instead of decorators, lines in the docstring can start with `requires:`,
`ensures:` or `invariant:` (also with a leading colon, `:ensures:`). Lines indented deeper than a
clause line continue it. Indentation is measured as Python's docstring rules measure it: a tab
moves to the next multiple of 8 columns. A `#` comment in a clause ends at the end of its own
line, so it does not swallow the continuation lines after it; a `#` inside a string literal is
not a comment.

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

```console
$ custodes audit fee_doc.py
Custodes 0.1.0: 1 function audited in 1 file
files: fee_doc.py

fee  fee_doc.py:4 ──────────────────────────────────────────────────────────────
Contract
    requires amount >= 0
    ensures  result == min(amount // 100, MAX_FEE)
    ensures  0 <= result and result <= MAX_FEE
...
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: running it on 50 sampled valid inputs agrees with the proof
Mutation analysis (symbolic): MKS 1.00 (6/6) meets the threshold 0.85
...
        WARNING  REDUNDANT_CLAUSE  in `fee`
            The postcondition `0 <= result and result <= MAX_FEE` (line 9) is
            redundant: given the preconditions it is implied by the other
            postconditions, so removing it does not change which return values
            are allowed.
...
Verdict: PASSED
```

### 5.2 What Custodes reads

- Custodes reads contracts **statically**: it parses the file and never imports or runs it to
  find the contracts. (Engines 2 and 4 do run the code later, in the sandbox.)
- A **module-level** `def` with at least one clause is audited. An `async def` with a contract
  is a load error ("async functions are not supported").
- A contract anywhere else is **not** audited, and each one is a CRITICAL `UNSUPPORTED_SPEC`
  load error that names the function (`Account.withdraw`, `outer.<locals>.bump`): contracts on
  methods, on nested functions, on functions defined inside a module-level `if`, `try`, `with`,
  `for` or `while` block, and contracts applied without the `@` syntax. So the gate fails
  instead of passing silently. An example with three such contracts (`places.py`):

  ```python
  import sys

  from custodes import ensures, requires

  if sys.version_info >= (3, 11):

      @ensures("result >= 0")
      def magnitude(x: int) -> int:
          return abs(x)

  def outer(n: int) -> int:
      @ensures("result > n")
      def bump(m: int) -> int:
          return m + 1

      return bump(n)

  checked = ensures("result >= 0")(lambda x: x)
  ```

  ```console
  $ custodes audit places.py
  Custodes 0.1.0: 0 functions audited in 1 file
  files: places.py
  No function with a specification was found.

  Findings: none

  File-level errors (3)
      CRITICAL  UNSUPPORTED_SPEC  in `magnitude`
          places.py:8: `magnitude`: has a contract (`@ensures('result >= 0')`),
          but the function is defined inside a module-level `if` block (line 5),
          so whether this definition runs depends on run-time conditions and it is
          not audited.  Define the function directly at module level, or remove
          the contract
          location: places.py:8
      CRITICAL  UNSUPPORTED_SPEC  in `outer.<locals>.bump`
          places.py:14: `outer.<locals>.bump`: has a contract (`@ensures('result >
          n')`), but contracts on nested functions are not audited (Custodes
          audits module-level functions only).  Define the function at module
          level, or remove the contract
          location: places.py:14
      CRITICAL  UNSUPPORTED_SPEC  in `checked`
          places.py:20: `checked`: line 20 applies Custodes' `ensures` outside a
          decorator of a module-level function (`ensures('result >= 0')`):
          Custodes cannot tell which function this contract is attached to, so it
          is not audited.  Write the contract as `@ensures(...)` directly above a
          module-level `def`
          location: places.py:20
  ...
  error: nothing was audited: 3 load errors (listed in the report)
  $ echo $?
  2
  ```

- Besides `from custodes import ensures` (also `import custodes as cu` with `@cu.ensures`),
  two more spellings are read: an alias such as `pre = requires`, and a decorator variable
  such as `positive_result = ensures("result > 0")` used as `@positive_result`. Each must be a
  plain assignment directly in the module body and the name's only binding. The optional-import
  idiom works too, for code that must also run where Custodes is not installed. The `try`
  block may only import Custodes names:

  ```python
  try:
      from custodes import ensures, requires
  except ImportError:  # Custodes is not installed: the decorators change nothing

      def requires(clause):
          return lambda fn: fn

      def ensures(clause):
          return lambda fn: fn
  ```

  With Custodes installed, the contracts are audited as usual. Without it, the module still
  imports and its functions run unchanged. A decorator name that may be Custodes'
  or something else (bound again later, or bound inside an `if` block) is a load error for each
  function it decorates ("Custodes cannot tell whether it attaches a contract, so this function
  is not audited").
  Names bound only to another library (for example `icontract.ensure`) are not contracts,
  unless `--libraries` reads that library ([5.5](#55-contracts-written-with-icontract-or-deal)).
- Parameters must be plain positional parameters with type annotations, and the return type
  must be annotated.
- A function with a contract that is defined again later in the same module is an error. So is
  one whose name any function declares `global`, at any line, because that function may rebind
  it when it runs. The message for such a `double` (`spellings.py`, with `global double` on
  line 24):

  ```text
  CRITICAL  UNSUPPORTED_SPEC  in `double`
      spellings.py:29: `double`: declared `global` at line 24 in a function,
      which may rebind `double` whenever it runs; the function that runs may
      then not be this one, so it cannot be audited.  Do not rebind a
      contracted function
  ```

### 5.3 Patterns for strong postconditions

1. **Relate the result to the inputs exactly.** `result == ...` tells more than `result >= 0`.
   Bounds such as `0 <= result <= price` are useful extra facts, but alone they are weak
   ([1.2](#12-weak-specs)).
2. **Cover every case.** Write one `implies(<case>, result == ...)` per case, and make sure the
   cases together cover every valid input. The tutorial's `fee` contract has one clause per
   branch. When a case is missing, `UNDERSPECIFIED_OUTPUT` names an input from it.
3. **Write from the requirement, not from the code.** A postcondition copied from the
   implementation is strong but proves nothing new. An independent formulation finds real bugs
   ([4.1](#41-review-contracts-written-by-an-ai-agent)).
4. **State what must not change.** For example "a declined withdrawal returns the balance
   unchanged": `implies(amount > balance, result == balance)`. For lists, state the length and
   the elements:

   ```python
   @ensures("len(result) == len(xs)")
   @ensures('forall("i", 0, len(xs), result[i] == xs[i] * 2)')
   def doubled(xs: list[int]) -> list[int]:
   ```

5. **For "find" functions, say both "is one of" and "is the best".** The maximum of a list:

   ```python
   @requires("len(xs) > 0")
   @ensures('forall("i", 0, len(xs), xs[i] <= result)')
   @ensures('exists("i", 0, len(xs), xs[i] == result)')
   def maximum(xs: list[int]) -> int:
   ```

6. **Be explicit at the boundaries.** Decide `<` or `<=` on purpose, and compare with a second
   spec when in doubt ([4.4](#44-detect-intent-drift-between-two-specs)). Mutants such as
   `<` → `<=` are killed only when the contract says what happens at the boundary.
7. **Guard partial operations.** `xs[0]`, `a // b`, `a % b` and `a / b` can raise. Guard them
   with `implies(...)` or a precondition.
8. **Use domain bounds on purpose.** Realistic bounds (`@spec_meta(domain_bounds={"amount": (0,
   10**9)})`) help the sampler reach realistic values in dynamic mode. But bounds restrict every
   query, so code outside them is never checked ([5.4](#54-common-mistakes-and-how-custodes-reports-them)).
9. **For `float` results, use a relative tolerance.** Exact equality on floats holds in real
   arithmetic but often fails in Python. The audit's cross-check can catch that, but only on
   the inputs it samples ([section 8](#8-limits-when-not-to-trust-a-result)). This contract
   passes the gate and holds in Python for ordinary values (200,000 random amounts between 0 and
   1,000,000 all passed a runtime check). It still fails for the smallest subnormal amount,
   `5e-324`, because `5e-324 / 3` rounds to `0.0`, and the audit's 50 cross-check samples do not
   include it:

   ```python
   @requires("0.0 <= amount <= 1000000.0")
   @ensures("abs(result * 3 - amount) <= 1e-9 * amount")
   def third(amount: float) -> float:
       return amount / 3
   ```

   A tolerance allows several results, so expect an `UNDERSPECIFIED_OUTPUT` warning. An
   *absolute* tolerance (`<= 1e-9`) is weaker: it lets `return 0.0` survive for tiny amounts
   (the audit shows MKS 0.40 for it).
10. **Mark intentionally loose functions.** If several results are correct (for example "return
    any free port"), use `@spec_meta(nondeterministic=True)`. This only turns off
    `UNDERSPECIFIED_OUTPUT`. Mutants that return another allowed value still survive, so such a
    function can fail the MKS gate (`port.py`):

    ```python
    from custodes import ensures, requires, spec_meta

    @spec_meta(nondeterministic=True, domain_bounds={"lo": (1024, 65535), "hi": (1024, 65535)})
    @requires("lo <= hi")
    @ensures("lo <= result <= hi")
    def pick_port(lo: int, hi: int) -> int:
        return lo
    ```

    ```console
    $ custodes audit port.py
    ...
    Mutation analysis (symbolic): MKS 0.50 (1/2) is below the threshold 0.85
    ...
                witness: lo=1024, hi=1025 -> reference=1024, mutant=1025
    ...
    Verdict: FAILED
        - `pick_port`: mutation kill score 0.50 is below the minimum 0.85
    ```

    The surviving mutant is `return lo + 1`. Audit such functions in a separate run with a
    lower `--min-mks`, and say why in your review notes.

### 5.4 Common mistakes and how Custodes reports them

| Mistake | Example | What Custodes reports | Fix |
|---|---|---|---|
| Preconditions that contradict each other, or a range with no value of the type | `0 < percent < 1` on an `int` | `VACUOUS_PRECONDITION` (CRITICAL), naming the conflicting clauses | Fix the range or the type. |
| Postconditions that contradict each other | `result == 0` and `result == 7` | `UNSATISFIABLE_SPEC` (CRITICAL) | Make the cases exclusive (`implies(...)`). |
| A postcondition that does not constrain `result` | `len(xs) > 0` repeated as a postcondition; `result == result` | `TAUTOLOGICAL_POSTCONDITION` (CRITICAL) | Say something about `result`. |
| Only bounds or a sign | `result >= 0` | `WEAK_SPEC`, `UNDERSPECIFIED_OUTPUT` | Exact result per case. |
| A missing case | no clause for `amount >= 100` | surviving mutants in that branch, `UNDERSPECIFIED_OUTPUT` with an input from it | Add the case. |
| An unguarded partial operation | `result == total // count` with `count >= 0` allowed | `PARTIAL_CLAUSE`; often also `IMPL_VIOLATION` at the failing input | Guard with `implies` (example below). |
| The same fact twice | `result >= 0` next to exact clauses | `REDUNDANT_CLAUSE` (WARNING, harmless) | Remove it, or keep it as documentation. |
| Boundary off by one between code and contract | code `<=`, contract `<` | `IMPL_VIOLATION` with the boundary input, when the two give different results there | Decide which is intended. |
| Domain bounds or preconditions that hide code | bounds `(0, 99)` while the code has a branch for `amount >= 100` | Many `equivalent` mutants; the hidden branch is never checked | Widen the bounds, or remove the dead branch. |
| Unsupported construct | `sorted(xs)`, `s.startswith("X")`, `dict` parameters | `UNSUPPORTED_SPEC` (CRITICAL load error, the function is not audited) | Rewrite with supported operators. |
| Contracts on methods | `@ensures` on a method of a class | `UNSUPPORTED_SPEC` (CRITICAL load error naming `Class.method`); the method is not audited | Move the logic into a module-level function. |
| Exact float equality | `result * 3 == amount` | Z3 proves it for real numbers. The cross-check can find a Python input that breaks it (for this example it does): `IMPL_VIOLATION` with `PROOF_CONTRADICTED` ([section 8](#8-limits-when-not-to-trust-a-result)) | Use a relative tolerance. |

**Example: an unguarded division.** `average.py`:

```python
from custodes import ensures, requires

@requires("count >= 0")
@ensures("result == total // count")
def average(total: int, count: int) -> int:
    if count == 0:
        return 0
    return total // count
```

```console
$ custodes audit average.py
...
Implementation: VIOLATED (symbolic)
    counterexample: total=0, count=0 -> result=0
    note: the concrete call returns 0, which violates postcondition `result ==
    total // count` (line 5)
    failing clause: `result == total // count`
...
    WARNING (1)
        WARNING  PARTIAL_CLAUSE  in `average`
            The postcondition `result == total // count` (line 5) cannot be
            evaluated for a valid input and a result that pass the preceding
            postconditions: for total=0, count=0, result=0 it raises in Python
            (`floordiv` raised ZeroDivisionError: integer division or modulo by
            zero); such outputs are treated as violating the clause (an
            evaluation error is a violation, ADR 0002), i.e. no implementation
            may return them for that input. Guard it, e.g. with implies(...), if
            that is not intended.
...
Verdict: FAILED
    - IMPL_VIOLATION in `average`: `average` violates postcondition `result ==
      total // count` (line 5) on the valid input total=0, count=0: it returns
      0.
    - `average`: the implementation is not verified (violated)
```

For `count == 0` the postcondition raises, so it does not hold, so no result is allowed. The fix
states both cases (`average_fixed.py`):

```python
@requires("count >= 0")
@ensures("implies(count > 0, result == total // count)")
@ensures("implies(count == 0, result == 0)")
```

```console
$ custodes audit average_fixed.py
...
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: running it on 50 sampled valid inputs agrees with the proof
Mutation analysis (symbolic): MKS 1.00 (11/11) meets the threshold 0.85
    11 candidates, 11 evaluated: 11 killed, 0 survived, 0 equivalent, 0
    undecided, 0 unknown

Findings: none

Verdict: PASSED
```

**Example: bounds that hide a branch.** The tutorial's `fee` with only two clauses, and domain
bounds that stop below 100 (`fee_bounded.py`):

```python
@spec_meta(domain_bounds={"amount": (0, 99)})
@requires("amount >= 0")
@ensures("implies(premium, result == 0)")
@ensures("implies(not premium and amount < 100, result == 5)")
```

```console
$ custodes audit fee_bounded.py
...
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: running it on 50 sampled valid inputs agrees with the proof
Mutation analysis (symbolic): MKS 1.00 (13/13) meets the threshold 0.85
    22 candidates, 22 evaluated: 13 killed, 0 survived, 9 equivalent, 0
    undecided, 0 unknown

Findings: none

Verdict: PASSED
```

It passes with MKS 1.00, and the 5% branch is never checked. The 9 "equivalent" mutants are the
6 mutants of `return amount // 20`, which no allowed input reaches, and 3 changes to the test
`amount < 100` (`if True`, `amount <= 100`, `amount < 101`), which no allowed input can tell
apart. A high `equivalent` count is the sign to look for.

### 5.5 Contracts written with icontract or deal

With `--libraries icontract`, `--libraries deal` or both (`AuditConfig.contract_libraries`),
`custodes audit` and `custodes diff` also read the decorators of those libraries (ADR 0026). The
lambda in each decorator becomes a clause and goes through the same checks as a `@requires` or
`@ensures` clause. Reading is static: neither library is imported, and neither needs to be
installed for its contracts to be read. To run the code (cross-checks, dynamic mode), the
library must be installed where Custodes runs. Without it, the cross-check is reported as
`PROOF_UNCHECKED` ("No module named 'deal'"), and a function outside the symbolic subset is not
verified.

| Decorator | Read as | The lambda's parameters |
|---|---|---|
| `@icontract.require(lambda x, y: ...)` | precondition | any of the function's parameters (icontract passes them by name) |
| `@icontract.ensure(lambda result, x: ...)` | postcondition | any of the function's parameters, and `result` |
| `@deal.pre(lambda x, y: ...)` | precondition | exactly the function's parameters, in order, or `_` (`lambda _: _.x > 0`). deal passes the call's arguments as given, by position or by name. |
| `@deal.post(lambda r: ...)` | postcondition | one parameter, the return value (any name except `_`) |
| `@deal.ensure(lambda x, y, result: ...)` | postcondition | the function's parameters in order, then `result`, or `_` (`_.result`) |
| `@deal.has(...)`, `@deal.pure`, `@deal.safe`, `@deal.example(...)` | nothing | they say nothing about values (`safe` says the function never raises, which Custodes requires anyway). Alone, they do not make a function audited. |

The decorators may be spelled `icontract.require`, `ic.require` (after `import icontract as
ic`), `require` (after `from icontract import require`), or through a module-level variable
(`positive = deal.pre(lambda x: x > 0)`, used as `@positive`). Clauses keep the decorator order,
mixed with Custodes' own clauses. In a lambda, `deal.implies(a, b)` is Custodes' `implies(a, b)`.
The other arguments (`description`, `enabled`, `error`; `message`, `exception`) do not change
the condition and are ignored. A contract with `enabled=False` is still read.

A function whose contract Custodes cannot read completely is a CRITICAL `UNSUPPORTED_SPEC` load
error that names the decorator and the reason, and the function is not audited at all. This
happens for:
- a condition that is not a lambda;
- `OLD` or `@icontract.snapshot`;
- lambda defaults or `*args`;
- lambda parameters that break the library's convention above;
- a name in the lambda that is a parameter of the function but not of the lambda (when the
  contract runs, it is a module global);
- Custodes' clause helpers (`forall`, `implies`, ...) not imported from deal;
- a builtin the module rebinds;
- comprehensions;
- `@deal.raises` and `@deal.reason` (Custodes does not model the exceptions a contract
  allows);
- `@deal.chain`, `@deal.inherit`, `@deal.dispatch`, invariants, and any other member of the
  library used as a decorator.

Contracts on methods or nested functions, and contracts applied by a call (`deal.pre(...)(g)`),
are reported as for Custodes' own decorators ([5.2](#52-what-custodes-reads)).

Without `--libraries`, nothing of the library is read. A function whose only contracts are its
decorators is skipped. It is counted in the report's `unread_contracts` (`{"deal": 1}`), and the
terminal report and stderr name the option that reads it:
`not audited: 1 function with deal contracts, which are read only with --libraries deal`. A
function that also has Custodes clauses is a load error: auditing them alone would report a
partial contract as complete. [Manual 7.7](MANUAL.md#77-contracts-written-with-icontract-or-deal)
has a worked example.

## 6. Reading a report

### 6.1 The terminal report

`custodes audit` prints, in this order:

1. A header: `Custodes 0.1.0: N functions audited in M files` and the list of files.
2. For each function, a block that starts with a rule line `name  path:line ────`:
   - `Contract`: the clauses, in source order.
   - `Engine 1 checks`: one row per Z3 query, with its answer, its time in ms and its clause.
   - `Implementation:` the Engine 4 status and mode; for a proof the `cross-checked:` line; for
     dynamic mode `dynamic because:` and the sample counts; for `VIOLATED` the counterexample.
   - `Mutation analysis`: the MKS, the counts, and up to five surviving mutants. When the
     implementation is `VIOLATED`, a note under the survivors says that a survivor may be the
     correct behaviour.
3. `Findings (... critical, ... warning, ... info)`, grouped by severity.
4. `File-level errors`: files or functions that could not be loaded.
5. `Verdict: PASSED` or `Verdict: FAILED`, with one line per failure reason.

### 6.2 Engine 1 checks: which answer is good

| Check | Question Z3 is asked | Good answer | Other answers |
|---|---|---|---|
| `vacuous_precondition` | Is there a valid input? | `SAT` | `UNSAT`: `VACUOUS_PRECONDITION` (CRITICAL); Engine 1 stops. `UNKNOWN`: the gate fails. |
| `unsatisfiable_spec` | Is there a valid input with an allowed result? | `SAT` | `UNSAT`: `UNSATISFIABLE_SPEC` (CRITICAL). `UNKNOWN`: the gate fails. |
| `tautological_postcondition` | Is there a valid input with a *forbidden* result? | `SAT` | `UNSAT`: `TAUTOLOGICAL_POSTCONDITION` (CRITICAL). `UNKNOWN`: the gate fails. |
| `redundant_precondition[i]`, `redundant_postcondition[j]` | Can this clause be false while all the others hold? | `SAT` | `UNSAT`: `REDUNDANT_CLAUSE` (WARNING). Only run when there is more than one clause of that kind. |
| `underspecified_output` | Is there a valid input with two different allowed results? | `UNSAT` | `SAT`: `UNDERSPECIFIED_OUTPUT` (WARNING). Not run for `nondeterministic=True`. |
| `partial_precondition[i]`, `partial_postcondition[j]` | Can this clause raise on an input the earlier clauses accept? | `UNSAT` | `SAT`: `PARTIAL_CLAUSE` (WARNING). Only for clauses that can raise. |

The first three are the **hard gate**. An `UNKNOWN` answer on any other check adds a
`SOLVER_UNKNOWN` warning but does not fail the gate.

### 6.3 Implementations, mutants and witnesses

**The implementation line.**

```text
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: running it on 50 sampled valid inputs agrees with the proof
```

```text
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: no, the implementation could not be run (see PROOF_UNCHECKED)
```

```text
Implementation: VERIFIED_BOUNDED (dynamic)
    dynamic because: line 7: loops are not supported (only loop-free code is
    translated symbolically)
    samples: 200 tested, 0 not run, 0 inconclusive
```

```text
Implementation: VIOLATED (symbolic)
    counterexample: amount=101, premium=False -> result=10
```

```text
Implementation: VIOLATED (dynamic)
    dynamic because: Z3 proved the contract, but running the implementation on
    sampled valid inputs to cross-check the proof contradicts it (the float ->
    Real abstraction)
    samples: 50 tested, 0 not run, 0 inconclusive
```

The cross-check runs up to 50 inputs, fewer when fewer valid inputs exist (a function of two
`bool` parameters shows `running it on 4 sampled valid inputs`). The last form is a proof that
the cross-check contradicted ([section 8](#8-limits-when-not-to-trust-a-result) has the full
example).

In dynamic mode, *not run* samples were stopped by the sandbox for reasons that are not the
function's fault (for example the worker's total time ran out); *inconclusive* samples are
samples whose postconditions could not be evaluated. Neither counts as evidence.

**The mutation line.**

```text
Mutation analysis (symbolic): MKS 0.10 (2/20) is below the threshold 0.85
    22 candidates, 22 evaluated: 2 killed, 18 survived, 2 equivalent, 0
    undecided, 0 unknown
```

*Candidates* are the mutants that could be generated; at most `--max-mutants` (50) are
evaluated. The six mutation families are: arithmetic (`+`→`-`, `+`→`*`, `-`→`+`, `*`→`//`,
`//`→`*`), relational (`<`→`<=`, `<`→`>`, `<=`→`<`, `>`→`>=`, `>`→`<`, `>=`→`>`, `==`→`!=`,
`!=`→`==`), constant (integer `c` → `c + 1`, `c - 1`, `0`), branch (the test of an `if`/`elif`
or of a conditional expression → `True`, `False`), boolean (`and`↔`or`, `not x` → `x`), and
return (`return 0` or `return e + 1` for
`int`, `return 0.0` or `return e + 1` for `float`, `return not e` for `bool`; none for `str` and
`list`).

**A surviving mutant.**

```text
    Surviving mutants (5 of 18)
        M001 [branch, symbolic] line 8: `if premium` -> `if True`
            --- original
            +++ mutant
            @@ -4,3 +4,3 @@
                 """The fee for a payment of `amount` cents."""
            -    if premium:
            +    if True:
                     return 0
            witness: amount=0, premium=False -> reference=5, mutant=0
```

The header gives the mutant's id, its family, how it was classified (`symbolic` by Z3, or
`dynamic` by running), its line and the change. The diff shows the change in context. The
witness shows one input, the original's result (`reference`) and the mutant's result: the
contract accepts both. If a program raised or timed out, its output is shown as `<raises>` or
`<timeout>`.

**Witness notation in other places.**

| Where | Form | Meaning |
|---|---|---|
| `UNDERSPECIFIED_OUTPUT` | `amount=0, premium=False -> r1=1, r2=0` | Both results are allowed for that input. |
| `IMPL_VIOLATION` | `amount=101, premium=False -> result=10` | The code returns `result`, which breaks the named clause. |
| `PARTIAL_CLAUSE` | `total=0, count=0 -> result=0` | The clause raises for these values. |
| `diff` | `input: total=50` / `output: result=0` / ALLOWS, FORBIDS | How each spec treats that input and output. |

Witnesses from Z3 are minimised (small numbers are preferred) and replayed in Python. A `note:`
line explains the replay ("concrete replay agrees: ...").

### 6.4 Every finding kind

This is the complete list (the `FindingKind` enum in `reporting/models.py`). The SARIF rule id is
the kind.

| Kind | Severity | From | Meaning | What to do |
|---|---|---|---|---|
| `VACUOUS_PRECONDITION` | CRITICAL | Engine 1 | No input satisfies the domain bounds and preconditions. A minimal set of conflicting clauses is named. Engine 1 stops; Engine 2 is skipped. | Fix the contradictory clauses or bounds. |
| `UNSATISFIABLE_SPEC` | CRITICAL | Engine 1 | No valid input has any allowed result: the postconditions contradict each other or the preconditions. | Make the cases consistent. |
| `TAUTOLOGICAL_POSTCONDITION` | CRITICAL | Engine 1 | Every result is allowed for every valid input (also when there is no postcondition). | Add clauses that constrain `result`. |
| `REDUNDANT_CLAUSE` | WARNING | Engine 1 | The clause follows from the others. Interchangeable duplicates and guards are named. | Optional: remove it. |
| `UNDERSPECIFIED_OUTPUT` | WARNING | Engine 1 | Some valid input allows two different results (witness `r1`, `r2`). | Pin the result, or mark the function `nondeterministic=True`. |
| `PARTIAL_CLAUSE` | WARNING | Engine 1 | The clause can raise in Python on inputs the earlier clauses accept; there it counts as false. | Guard with `implies(...)` or a precondition. |
| `WEAK_SPEC` | WARNING | Engine 2 | The MKS is below the threshold. Lists up to five survivors with diffs and witnesses. The gate fails through the failure reason "mutation kill score ... is below the minimum". | Strengthen the postconditions using the survivors. |
| `PRECONDITION_DISAGREEMENT` | WARNING | Engine 3 | An input that exactly one spec accepts (or, without a witness, domain bounds that do not overlap). | Decide which inputs are valid. |
| `POSTCONDITION_DISAGREEMENT` | WARNING | Engine 3 | An input both specs accept and a result that one allows and the other forbids. | Decide the intended result. |
| `IMPL_VIOLATION` | CRITICAL | Engine 4 | The implementation raises, returns the wrong type, or returns a result that breaks a postcondition on a valid input; in dynamic mode also a call that exceeds the per-call time limit. | Fix the code, or the contract if it is wrong. |
| `IMPL_UNVERIFIED` | WARNING | Engine 4 | Engine 4 ended `UNKNOWN`: no proof and no conclusive sample (or the module could not be loaded in the sandbox). The gate fails ("the implementation is not verified (unknown)"). | Read the reason; make the module loadable; raise time limits. |
| `PROOF_CONTRADICTED` | WARNING | Engine 4 | Z3 proved the contract, but running the implementation on a sampled valid input breaks it. The verdict is `VIOLATED` (the `IMPL_VIOLATION` next to it fails the gate). The message names the input and the cause: the `float` abstraction, a character above U+2FFFF, a call that does not finish in time, or a symbolic model that does not match the code. | Fix the code or the contract for that input; for floats, use tolerances. |
| `PROOF_UNCHECKED` | INFO | Engine 4 | Z3 proved the contract, but the cross-check could not run the implementation (for example no valid input exists, or the module does not load in the sandbox). The verdict rests on the proof alone. | Read the reason. |
| `SOLVER_UNKNOWN` | WARNING | Engines 1 to 4, `audit-tests` | Z3 answered unknown for a query (timeout, or quantifiers too hard). Never a pass. On a hard-gate check the gate fails; elsewhere the engine falls back to sampling or leaves the check undecided. In `audit-tests`, an undecided static check fails the gate. | Raise `--timeout-ms`, simplify the clause, add domain bounds; for quantifiers, raise `quantifier_bound` (API). |
| `UNSUPPORTED_SPEC` | CRITICAL | loader | A file or function could not be loaded: missing or unreadable path, syntax error, unsupported type or construct, `--fn` not found; for `audit-tests`, a test or target file that cannot be read or parsed. Also a contract that is not audited (on a method, a nested function, a function inside an `if`/`try`/`with`/`for`/`while` block, or applied without `@`), and a contracted function that may be rebound. | Fix the construct or the path; move the contract to a module-level function. |
| `SYMBOLIC_FALLBACK` | INFO | Engines 2, 4 | The code was run on samples instead of being translated to Z3 (loops, calls to non-builtin functions, list literals and other unsupported constructs, module code that can change at run time what a name refers to; for mutants also an UNKNOWN query, while Engine 4 reports an UNKNOWN query as `SOLVER_UNKNOWN`). The result is bounded evidence, not a proof. | Accept it, or write the function without loops for a proof. |
| `FLOAT_ABSTRACTION` | INFO | Engines 1 to 4 | `float` values were analysed as exact real numbers. | Do not trust exact float equalities; use tolerances and runtime checks. |
| `STRING_ABSTRACTION` | INFO | Engines 1 to 4 | `str` values were analysed as Z3 strings, whose characters end at U+2FFFF. | Usually nothing; matters only for characters above U+2FFFF. |
| `WITNESS_REPLAY_MISMATCH` | WARNING | Engines 1 to 4 | A witness from Z3 does not reproduce in Python, usually because of the float abstraction. The symbolic verdict is kept. | Treat that verdict with care; check the input by hand or with a runtime check. |
| `NO_ASSERTIONS` | CRITICAL | `audit-tests` | The test has no assertion that can run: none at all, or only after a `return`/`raise` or in an `if False:` branch. These count: `assert`; `raise` outside an `except` handler (a skip, `raise unittest.SkipTest(...)` or `raise pytest.skip.Exception(...)`, is no assertion); `pytest.raises`, `pytest.warns`, `pytest.deprecated_call` and `pytest.fail`; `self.assert*` and `self.fail`; mock `assert_*` methods; calls of `pytest_check`, `approvaltests` and Playwright's `expect`, and of library functions named `assert*`, `check*`, `verify*` or `expect*`; and helpers with an assertion that the test calls or passes on (nested functions, functions and classes of the test file, methods reached through `self`, `cls`, `super()` or a base class of the same file, and functions imported from the project's own files, where only an `assert`, an assertion call or `raise AssertionError` counts: an error that the code under test raises is not a check, but an `assert` inside it is taken as one). A function whose code Custodes can read is judged by that code, whatever its name: a `check_stock()` of the code under test without an assertion is no assertion. Not reported: a `@given` test without assertions (it checks that nothing raises), a test skipped unconditionally (`@pytest.mark.skip`, `@unittest.skip` or `pytestmark` on it or its class), and one that always skips itself (a `pytest.skip()`, `self.skipTest()` or `raise unittest.SkipTest(...)` statement of its body, before any `return` or `raise`). An assertion in a `try` body whose handler swallows the error still counts: that handler is a `BROAD_EXCEPTION_SWALLOW`. | Assert on the result, or use `pytest.raises` for an expected error. |
| `TAUTOLOGICAL_ASSERTION` | CRITICAL (WARNING in a test about NaN or equality, or when the proof assumes stable reads) | `audit-tests` | The assertion cannot fail: a true constant, a non-empty tuple (`assert (x, "message")`), a mock attribute typo (`assert m.called_once_with(...)` or `assert m.called_once`: always true on Python 3.11, an `AttributeError` on 3.12 and later), or a condition that Z3 proves true for every value (`len(x) >= 0`, `x is x` for a plain name) or for every number (`x == x`, `x >= 0 or x < 0`; `details.holds_for` says which). A proof that holds only if reading the same attribute or item twice gives the same value (`obj.size == obj.size`) is a WARNING with `details.assumes: "stable reads"`. | Compare with an expected value; for NaN use `math.isnan`. |
| `BROAD_EXCEPTION_SWALLOW` | HIGH | `audit-tests` | `except:`/`except Exception:`/`except BaseException:` (or `except AssertionError:`) whose body only passes, logs, prints, returns or continues, unless an assertion checks the outcome afterwards (in `finally`, after the `try` on a name its body binds, or in the `else` of a retry loop), or the handler is cleanup in the `finally` of a `try` that holds the test's assertions; a broad handler whose `try` has an `else` that fails the test (the written-out `pytest.raises(Exception)`: it passes for any error, a `TypeError` from a typo too; a narrow handler such as `except ValueError:` with that `else` is no finding); `pytest.raises(Exception)` without `match=` whose error the test never reads; `self.assertRaises(Exception)`. | Catch the exception you expect and assert on it (`match=`, `assertRaisesRegex`), or let errors propagate. |
| `OVER_MOCKED_TEST` | HIGH (`evidence: proven`) or WARNING (`evidence: heuristic`) | `audit-tests` | Proven: the test makes or patches a mock, runs no production code (a call of anything but a mock, a patched stand-in or a framework function, or an import of a project module, counts as production code), and every assertion reads only values its own mocks produce, literals and framework names. A patch that still runs the real code (`wraps=`, a `side_effect` function, a replacement that is not a constant, a mock or a function of the test file) is no stand-in, and neither is a name imported before the patch (`from shop.cart import total` keeps the real function). Heuristic: the test patches the function it is named after (`test_discount` and `shop.pricing.discount`) and calls the stand-in in its place. | Call the real code and mock only its dependencies. |
| `TRIVIAL_HYPOTHESIS_ASSUME` | HIGH (WARNING when the proof assumes stable reads) | `audit-tests` | `assume(False)`, `assume` calls that contradict each other, or an assumption that no value the strategy generates can meet (Z3, with the bounds of `st.integers`, `st.floats`, `st.just` and `st.sampled_from`). The property is never checked. | Fix the assumption or the strategy bounds. |
| `WEAK_TEST_SUITE` | HIGH | `audit-tests --target` | The tests that import a target function kill fewer of its mutants than `--min-mks`. Names the first three survivors; the report has a diff for each. | Add assertions that fail for the surviving changes. |

### 6.5 The verdict and its failure reasons

Each failure reason is one sentence. These are the forms (from `AuditReport.failure_reasons`;
`f` is the function, words in angle brackets are filled in):

```text
<KIND> in `f`: <the message of a CRITICAL finding>
`f`: the solver could not decide the hard-gate check <check>; an undecided check is not a pass
`f`: the solver could not decide the hard-gate checks <checks>; an undecided check is not a pass
`f`: the implementation is not verified (violated)
`f`: the implementation is not verified (unknown)
`f`: mutation kill score <mks> is below the minimum <min_mks>
`f`: 1 mutant could not be classified; the mutation kill score (<mks>) could be as low as <lower bound> if it survives, below the minimum <min_mks>; an undecided mutant is not a pass
`f`: <n> mutants could not be classified; the mutation kill score (<mks>) could be as low as <lower bound> if they survive, below the minimum <min_mks>; an undecided mutant is not a pass
```

The last two forms appear when the MKS meets the threshold (or is undefined, shown as
`undetermined`) but the unknown mutants could pull it below (the MKS lower bound of
[2.6](#26-the-mutation-kill-score)).

Scores are printed with two decimals, and with more when two would hide the comparison: with
the default threshold, an MKS of 11/13 is printed `0.846`, never "0.85 is below the minimum
0.85". A threshold that two decimals cannot show is printed as given (`--min-mks 0.504`).

The JSON and SARIF outputs carry the same list as `failure_reasons`.

### 6.6 UNKNOWN results

`UNKNOWN` means "not decided". It is never counted as a pass. It appears:

- in the Engine 1 table (status `UNKNOWN`, with a `SOLVER_UNKNOWN` warning);
- as an implementation status (`IMPL_UNVERIFIED`);
- as a mutant status (counted in the MKS lower bound);
- as a `diff` verdict (exit code 1).

The usual causes are the time limit, hard nonlinear arithmetic, and quantifiers. Here a 1 ms
limit makes every hard-gate check undecided:

```console
$ custodes audit examples/withdraw.py --timeout-ms 1
...
Engine 1 checks
    check                        status     ms   clause
    ────────────────────────────────────────────────────────────────────────────
    vacuous_precondition         UNKNOWN   1.7
    unsatisfiable_spec           UNKNOWN   1.5
    tautological_postcondition   UNKNOWN   1.2
...
Implementation: VERIFIED_BOUNDED (dynamic)
    dynamic because: Z3 answered unknown for whether every value `withdraw`
    returns on a valid input satisfies the postconditions (timeout); the
    implementation was run on sampled valid inputs instead (bounded evidence,
    not a proof)
...
Verdict: FAILED
    - `withdraw`: the solver could not decide the hard-gate checks
      vacuous_precondition, unsatisfiable_spec, tautological_postcondition; an
      undecided check is not a pass
$ echo $?
1
```

The implementation fell back to sampling (`VERIFIED_BOUNDED`), but the gate still fails because
the contract itself was not checked. For what to do, see [section 9](#9-troubleshooting-and-faq).

When a query with `forall`/`exists` comes back unknown, the engines retry it with each
quantifier range limited to at most `quantifier_bound` (default 8) indices. A witness found this
way is genuine; "no witness within the bound" is reported as `UNKNOWN`, never as a proof.

### 6.7 The JSON report

`custodes audit --format json` writes the report's fields followed by the verdict:

```text
tool, version, files, functions[], errors[], min_mks, sandbox, changes, unread_contracts,
passed, failure_reasons
```

`unread_contracts` maps a contract library that was not enabled to the number of functions whose
only contracts it wrote ([5.5](#55-contracts-written-with-icontract-or-deal)); `{}` when there
are none.

`changes` is `null` unless the run was incremental (`--changed-only`, `--base`; see
[7.2](#72-custodes-audit-path)).

`sandbox` says how the code that ran was isolated: `mode`, `memory_limit`, `cpu_limit`,
`process_cleanup` and `warnings` ([8.1](#81-sandbox-modes-by-platform)). It is `null` when no code
ran (SMT-LIB2 files, or no function had an implementation to run).

Each entry of `functions` has `function`, `location`, `preconditions`, `postconditions`,
`uses_real_abstraction`, `vacuity` (`checks`, `findings`, `halted_early`), `verification`
(`status`, `mode`, `fallback_reason`, sample counts, `cross_check_samples` (the inputs a proof
was cross-checked on, 0 when it could not be), `counterexample`, `failing_clauses`,
`findings`), `mutation` (counts, `mks`, `threshold`, every mutant in `mutants` with `status`,
`diff` and `witness`, `findings`) and `findings`. Each finding has `kind`, `severity`,
`function`, `message`, `clause`, `location`, `witness`, `solver_status` and `details`. Two runs
with the same input and seed give identical JSON apart from the `elapsed_ms` fields.

An integer too long for Python to print is written as the string `"<int with N decimal
digits>"`, and non-finite floats as `null`.

## 7. Command and configuration reference

Every command has `--help`. The defaults below are copied from it.

### 7.1 `custodes`

```text
Usage: custodes [OPTIONS] COMMAND [ARGS]...
```

| Option | Meaning |
|---|---|
| `--version` | Show the Custodes version and exit (`custodes 0.1.0`). |
| `--help` | Show the help and exit. |

Commands: `audit`, `audit-tests`, `diff`, `disambiguate`, `bench`, `mcp`. Without a command,
the help is printed and the exit code is 2.

### 7.2 `custodes audit PATH...`

Audits every function with a contract in the given Python (`.py`) and SMT-LIB2 (`.smt2`, `.smt`)
files and directories. Directories are searched recursively in sorted order; hidden
directories, `__pycache__` and symbolic links to directories are skipped. A path that does not
exist or cannot be read is a CRITICAL load error, and the other paths are still audited.

| Option | Default | Meaning |
|---|---|---|
| `-f, --format <terminal\|json\|sarif>` | sarif for an `--output` file ending in `.sarif`, json for one ending in `.json`, terminal otherwise | Output format. |
| `--min-mks <float>` | `0.85` (range 0.0 to 1.0) | Minimum mutation kill score for the gate. |
| `--timeout-ms <int>` | `5000` (range 1 to 4294967295) | Per-query Z3 timeout in milliseconds. |
| `-o, --output <file>` | stdout | Write the report to this file and print a one-line summary instead. |
| `--fn <str>` | all functions | Audit only the functions with this name. |
| `--max-mutants <int>` | `50` (at least 1) | Most mutants evaluated per function. |
| `--samples <int>` | `200` (at least 1) | Inputs sampled per function in dynamic mode. |
| `--seed <int>` | `42` (range 0 to 4294967295) | Random seed for Z3 and the input samplers. |
| `--sandbox-mode <auto\|linux-rlimit\|posix-basic\|subprocess-timeout>` | `auto`: the strongest the platform has | Isolation of the code that runs ([8.1](#81-sandbox-modes-by-platform)). A mode stronger than the platform's is a usage error (exit 2). |
| `--libraries <list>` | none | Also read the contracts of these libraries, comma-separated: `deal`, `icontract` ([5.5](#55-contracts-written-with-icontract-or-deal)). An unknown name is a usage error (exit 2). |
| `--changed-only` | off | Audit only the files among the paths that changed since `HEAD`: staged, unstaged and untracked (not ignored) ones. |
| `--base <ref>` | none | Audit only the files among the paths changed since the merge base of `<ref>` and `HEAD`, committed or not. |

**Incremental runs** (`--changed-only`, `--base`; ADR 0025). git runs in the current directory,
which must be inside the repository. A renamed file counts under its new name; deleted files
are not audited. A file named on the command line that did not change is skipped too, but a
path that does not exist is still a CRITICAL load error. The report gets a `changes` object
(`base`, `merge_base`, `audited`, `skipped`, `no_targets`), and the terminal shows it as
`changes: 1 changed file audited, 2 unchanged skipped (compared with main at 3f2c…)`. When no
changed file is among the paths, the verdict is `NO_TARGETS` and the exit code 0, with
`warning: NO_TARGETS: no changed file to audit (...)` on stderr. Not inside a work tree, a ref
that does not name a commit (in a shallow clone: fetch it, or use `fetch-depth: 0`), a
repository without commits, no common ancestor, both options at once, or git missing: an
`error:` line and exit 2.

Exit codes: 0 when the gate passes, 1 when it fails, 2 when nothing could be loaded (every path
failed to load, or `--fn` matched nothing) or on a usage or internal error. An audit that finds
no function with a contract passes, with a warning on stderr. With `--output`, the summary looks
like this:

```console
$ custodes audit fee.py -o fee-report.json
Custodes 0.1.0: PASSED; 1 function in 1 file; findings: 0 critical, 0 warning, 0 info; JSON report written to fee-report.json
```

### 7.3 `custodes audit-tests TESTS_PATH...`

Audits a pytest or unittest test suite: do the tests check anything? The static checks read
every test function (`test_*` functions and methods of `Test*` classes and `unittest.TestCase`
subclasses) in the given files and directories (in a directory: `test_*.py` and `*_test.py`;
hidden directories, `__pycache__`, `site-packages`, `node_modules` and virtual environments are
skipped). Tests are collected as pytest collects them: only the last binding of a name counts (a
later assignment or import hides a test), definitions inside module-level `if`, `try` and `with`
blocks count, `__test__ = False` turns collection off (also as `TestX.__test__ = False` after
the definition), a `Test*` class with `__init__` or `__new__` is skipped, and methods inherited
from a base class in the same file are tests of the subclass too, unless the subclass binds the
name to something else. Each test
is named by its pytest node id, relative to the project root
(`tests/test_cart.py::TestCart::test_add`). With `--target`, mutation testing follows: each function under `--target` that a test
file imports and uses is changed one mutant at a time, and the test files that use it are run with
pytest against each mutant. Walkthrough: [Manual 7.6](MANUAL.md#76-check-that-your-tests-can-catch-bugs).

| Option | Default | Meaning |
|---|---|---|
| `--target <path>` | none: static checks only | The code under test, a file or a directory. |
| `-f, --format <text\|terminal\|json\|sarif>` | sarif for an `--output` file ending in `.sarif`, json for one ending in `.json`, text otherwise | Output format (`text` is `terminal`). |
| `-o, --output <file>` | stdout | Write the report to this file and print a one-line summary instead. |
| `--min-mks <float>` | `0.85` (range 0.0 to 1.0) | Minimum mutation kill score per target function. |
| `--no-mutation` | off | Run only the static checks, even with `--target`. |
| `--fail-on <critical\|high\|warning>` | `high` | Least serious severity of a finding that fails the gate (CRITICAL always does). The `--min-mks` rule applies whatever it is: a `WEAK_TEST_SUITE` fails the gate under `--fail-on critical` too. |
| `--max-mutants <int>` | `50` (at least 1) | Most mutants per target function. |
| `-j, --jobs <int>` | `1` | Test runs at the same time. All runs use the project directory as their working directory, so with more than 1, tests that write files there (instead of in `tmp_path`) can disturb each other and change the result; tests that keep to their own temporary files give the same result for any value. |
| `--python <str>` | this interpreter | The interpreter that runs the tests. It needs pytest (and your project's dependencies), not Custodes. |
| `--test-timeout <float>` | `300` seconds (at least 1, finite) | Time limit of the run on the original code; each mutant run gets `max(10, 3 × that run + 5)` seconds, at most this. |
| `--memory-mb <int>` | `4096` (at least 64) | Address-space limit of one test run, in MiB (in `linux-rlimit` mode only). |
| `--timeout-ms <int>` | `5000` | Per-query Z3 timeout of the static checks. |
| `--seed <int>` | `42` | Seed for Z3 and for Hypothesis (passed as `--hypothesis-seed`). |
| `--sandbox-mode <auto\|linux-rlimit\|posix-basic\|subprocess-timeout>` | `auto` | Isolation of the test runs ([8.1](#81-sandbox-modes-by-platform)). The report's `sandbox` field names it; it is `null` when no test ran. |
| `--changed-only`, `--base <ref>` | off | An incremental run, as for [`audit`](#72-custodes-audit-path): the static checks cover the changed test files only, and mutation testing the functions of changed target files only, run with every test file that uses them (changed or not). Unchanged target files are still read, so that names re-exported through them resolve. With no changed target file, mutation testing is skipped and does not fail the gate; with no changed test or target file, the verdict is `NO_TARGETS`. |

**Which files are targets.** Every `.py` file under `--target`, except test files (`test_*.py`,
`*_test.py`), `conftest.py`, files under an audited test path that lies inside the target
directory, and files in a directory named `tests` or `test` below it; so `custodes audit-tests .
--target .` mutates the project's code, not its test helpers. A single `--target` file is always
a target, whatever its name (`ab_test.py`).

**How mutation testing maps tests to functions.** Only explicit imports count: `from shop.cart
import total`, `import shop.cart` followed by `shop.cart.total(...)`, a class (its `__init__`;
the methods the file or its `conftest.py` files name as attributes, so a fixture that builds the
object counts; a property's setter or deleter where such an attribute is assigned or deleted),
star imports, and re-exports through a package's `__init__.py`, also with `from .core import *`
(up to five steps; for a single `--target` file the `__init__.py` files above it are read for
this). Imports in a `conftest.py` above a test file count for that file. Relative imports in a
test package (`from ..pricing import discount` in `src/shop/tests/`) count too, resolved as
pytest imports the file. Every import of a name counts: two tests that import different `price`
functions inside their bodies map to both. A name taken from a star import counts where the
function or module that uses it does not bind that name itself (a parameter named `discount`
is not the star-imported `discount`). A function no test file uses is listed as *unmapped*; if
nothing is mapped, the gate fails.

A target module may be imported under several names: `shop.pricing`, and through the
directories above its packages, up to the project root (never through it), also longer ones
(`app.shop.pricing`, or `acme.shop.pricing` in a namespace package `acme`). The report uses the
name the tests import it under; for a module no test imports, the name relative to `--target`
(through a directory without `__init__.py` inside a package: `shop.utils.money`). Paths are
compared with symbolic links resolved. Three kinds of name are not used for mapping: a name two
target files share (`utils` for `a/utils.py` and `b/utils.py`), a name that starts with a
standard-library module (`inspect`), and a name whose first part a directory pytest puts on
`sys.path` for the tests (the base directory of a test file, or of a `conftest.py` it loads)
also defines as a different file (a `tests/helpers.py` beside a `src/helpers.py`: `import
helpers` imports the test helper). A module left with no usable name gets a note, and its
functions are listed as unmapped.

**What it runs.** Without `--target` (or with `--no-mutation`), nothing: the static checks read
the files with `ast` and query Z3. With `--target`, your test suite runs, as `pytest` would run
it: with your permissions, environment, filesystem and network. Each run has a time limit, an
address-space limit (`--memory-mb`) and a CPU limit, and is killed with the processes it started
when it ends; it is not a security boundary ([SECURITY.md](../SECURITY.md)).

**How each run works.** Custodes never writes to your files. A fresh interpreter runs pytest
(`-x -q -p no:randomly`, then the test files that use the function), with `sys.path` as `python
-m pytest` would set it, and watches which target files the run imports. Your own options,
`addopts` and plugins are read as usual; after that, Custodes sets on pytest's parsed
configuration, for the plugins that are loaded, only what keeps the run in one process and
away from your files: no pytest-xdist workers (`-n`, `--dist`, `--tx`, `--looponfail`), no
pytest-cov data, no `--pastebin` upload, and a private, empty pytest cache (so `--lf`, `--ff`,
`--sw` select nothing from an earlier run, and nothing is written to your `.pytest_cache`).
When the tests import the mutated file, under whatever name and however it is found
(`sys.path`, an editable install, your own import hook, pytest's assertion rewriting through
`python_files` or `register_assert_rewrite`), the mutant's text runs in its place, through a
loader of the same kind (for pytest's rewriting, a plain one: an `assert` in the mutant fails
with a plain message), under the file's own path (so `__file__`, tracebacks, line numbers and
`inspect.getsource` show the mutant), with no bytecode read or written for it; every other module
is imported as usual. So the checks that an import hook adds (`beartype.claw`, typeguard's
`install_import_hook`) and the functions that a decorator compiles again from their source
(typeguard's `@typechecked`) apply to the mutant too; the tests cover beartype 0.23 and
typeguard 4.7. Each run has its own temporary directory (`TMPDIR`) and pytest
`--basetemp`, so your own `pytest-of-<user>` directories are left alone, and report, log and
debug files that your pytest options ask for (`--junitxml`, `log_file`, `--debug`) are written
into the run's directory, not your project. `PYTHONHASHSEED=0` and a fixed Hypothesis seed keep
runs repeatable. The tests must first pass on the original code and import the function's file;
if not, the function is *not tested* and the gate fails. A mutant is:

- **killed** when a test fails on it, in a run that imported the mutated file;
- **survived** when the tests pass and imported it;
- **unknown** when the run times out (also when pytest-timeout stops a test), cannot collect the
  tests (for example the mutant breaks an import; also with `--continue-on-collection-errors`),
  crashes, fails before it imports the mutated file, or imports it through a loader that cannot
  run a mutant's text (one that does not read source files), so the original code ran. Unknown is never counted as killed: the score is `killed / (killed + survived)`,
  and the gate also fails when unknown mutants could bring it below the minimum.

After the mutants, the tests run once more on the original code. If they no longer pass, they
are not repeatable (they depend on files or other state that earlier runs left behind), so no
failure is evidence about a mutant: the function is *not tested* and the gate fails. Ctrl-C
(exit 130) or SIGTERM (exit 143) stops every run at once and removes their temporary
directories. If Custodes itself is killed (SIGKILL), each run stops on its own as soon as it
notices; its temporary directory may then stay behind.

A test that starts its own subprocess runs the code from disk, not the mutant, so mutants of
code that runs only there survive.

**Suppressing a finding.** A comment `# custodes: ignore[NO_ASSERTIONS]` (several kinds:
`ignore[KIND, KIND]`; every kind: `# custodes: ignore`) on the line of the finding, on the
test's `def` or decorator lines, or on a comment line before the first statement of its body
moves the finding to the *suppressed* list; for `TAUTOLOGICAL_ASSERTION`,
`TRIVIAL_HYPOTHESIS_ASSUME` and `SOLVER_UNKNOWN`, any line of the statement counts. A kind
that does not exist, an unclosed bracket, a space before the bracket (`# custodes: ignore
[NO_ASSERTIONS]`) or other words (`# custodes: ignored`) suppress nothing. Suppressed findings
are reported (in SARIF with an `inSource` suppression), but do not fail the gate.

**The gate.** It fails on:

1. a test file that could not be read or parsed (`UNSUPPORTED_SPEC`);
2. any finding at least as serious as `--fail-on` (default HIGH; CRITICAL always);
3. a static check that Z3 could not decide (`SOLVER_UNKNOWN`);
4. with `--target`: no function mapped, no mapped function that could be mutated, a function
   not tested (its tests fail, time out or do not import it on the original code, or are not
   repeatable), a kill score below `--min-mks` (whatever `--fail-on` is), or unknown mutants
   that could bring it below.

Exit codes: 0 when the gate passes, 1 when it fails, 2 when no test file could be read, or on a
usage or internal error, 130 on Ctrl-C and 143 on SIGTERM. A run that finds no test passes, with a warning on stderr; with
`--target` it fails, because nothing was mutation-tested. The JSON report is the
`AuditTestsReport` model plus the two verdict keys `passed` and `failure_reasons`;
`custodes.reporting.models.AuditTestsReport.model_json_schema(mode="serialization")` is the JSON
Schema of the model, without those two keys. The SARIF log uses the same rules as `custodes
audit` (tagged `testing`), with mutation findings at the target function. Gate failures that are
not findings (a function not tested, unknown mutants that could lower the score) have no SARIF
result: they are in `runs[0].properties.custodes.failure_reasons`, next to `passed`.

### 7.4 `custodes diff FILE_A FILE_B`

Checks whether two specs are equivalent (Engine 3) and shows distinguishing witnesses. Spec B's
parameters are matched with spec A's by position.

| Option | Default | Meaning |
|---|---|---|
| `--fn <str>` | none | Compare this function; without it each file must hold exactly one function with a contract. |
| `-f, --format <terminal\|json>` | `terminal` | Output format. |
| `--timeout-ms <int>` | `5000` | Per-query Z3 timeout in milliseconds. |
| `--libraries <list>` | none | Also read the contracts of these libraries: `deal`, `icontract` ([5.5](#55-contracts-written-with-icontract-or-deal)). |

Exit codes: 0 when the specs are proved equivalent, 1 when they are inequivalent or the solver
could not decide, 2 on errors (for example a file that does not exist).

### 7.5 `custodes disambiguate --req TEXT --sig TEXT`

Generates candidate specs with an LLM, filters them (Engine 1) and clusters them (Engine 3). Needs
the `[llm]` extra and credentials ([4.5](#45-disambiguate-an-english-requirement-with-an-llm)).

| Option | Default | Meaning |
|---|---|---|
| `--req <str>` | required | The requirement in natural language. |
| `--sig <str>` | required | The Python signature, e.g. `"def withdraw(balance: int, amount: int) -> int"`. |
| `--samples <int>` | `5` (at least 1) | Candidate specs to generate. |
| `--model <str>` | `claude-opus-5-5` | The LLM. `claude` or `claude-...` uses Anthropic; `gpt`, `o1`, `o3`, `o4` (alone or followed by `-...`) use OpenAI. |
| `-f, --format <terminal\|json>` | `terminal` | Output format. |
| `--timeout-ms <int>` | `5000` | Per-query Z3 timeout in milliseconds. |

Exit codes: 0 when every valid candidate falls into one cluster, 1 when the candidates disagree
or none is valid, 2 on errors (no `[llm]` extra, no credentials, an API error, an unknown model
prefix). LLM sampling is not deterministic.

### 7.6 `custodes bench`

Runs the RLVR benchmark: scores the gold specs, the traps, or LLM candidates
([4.6](#46-rlvr-a-reward-for-spec-writing-models)).

| Option | Default | Meaning |
|---|---|---|
| `--suite <str>` | `starter` | A suite name in `custodes/bench/datasets`, or the path of a `.jsonl` suite file. |
| `--evaluate-traps` | off | Also score every planted trap; each must be caught (offline self-test). |
| `-f, --format <terminal\|json>` | `terminal` | Output format. The JSON fields are listed in [4.6](#46-rlvr-a-reward-for-spec-writing-models). |
| `-j, --jobs <int>` | the usable CPUs, at most 4 | Tasks evaluated in parallel, each in a fresh interpreter; `1` runs them in this process. |
| `--model <str>` | none | Score LLM-generated candidate specs from this model instead of the gold specs (needs the `[llm]` extra). Cannot be combined with `--evaluate-traps`. |
| `--samples <int>` | 5 | Candidates per task; only with `--model`. |
| `--timeout-ms <int>` | `5000` | Per-query Z3 timeout in milliseconds. |
| `--report-md <path>` | none | Also write the run as a Markdown report (below). The directory must exist. |

Exit codes without `--model`: 0 when every gold spec scores exactly 1.0, (with
`--evaluate-traps`) every trap is caught, and every test-suite task is judged as planted; 1
otherwise. With `--model`: 0 once every task is scored. 2 on errors, including (after the
report) a task that could not be generated or scored, and a report that cannot be written.

**Suites.** `--suite starter` is the 25-task RLVR suite. `--suite regression` is a small
offline corpus for CI: 2 spec tasks with vacuous, tautological, weak and inequivalent traps,
and 5 test-suite tasks. One of these is a good suite; in the other four the tests check
nothing, assert a tautology, mock the code they test, or are too loose. A suite file holds
two kinds of records, one per line
([`bench/datasets/README.md`](../src/custodes/bench/datasets/README.md) has the formats):
- spec tasks, which are scored with the RLVR reward;
- test-suite tasks (`"kind": "tests"`). Each is a module, its tests, and the failure modes
  planted in them, and is audited with `audit-tests` with its module mutated. It is caught
  when every planted mode is reported, or, with nothing planted, when its audit passes. With
  `--model`, test-suite tasks are not scored: the model writes specs, not tests. The report
  says how many were skipped.

**The Markdown report** (`--report-md`) has these sections:
1. The verdict, with the gold, trap and test-suite counts, or the model's mean rewards.
2. A table of failure modes: how many gold specs, traps, test suites or candidates showed
   each one. `VACUOUS_PRECONDITION`, `TAUTOLOGICAL_POSTCONDITION`, `WEAK_SPEC`,
   `TAUTOLOGICAL_ASSERTION`, `NO_ASSERTIONS`, `OVER_MOCKED_TEST` and `UNKNOWN` are always
   listed; other modes are listed when they occur. For a scored spec, the modes are:
   - its gate failure;
   - `IMPL_VIOLATION`: the reference implementation breaks it;
   - `WEAK_SPEC`: its kill score is below the minimum;
   - `PRECONDITION_DISAGREEMENT` and `POSTCONDITION_DISAGREEMENT`: proved differences from
     the gold;
   - `UNKNOWN`: an undecided check, which is never counted as a pass.

   For a test suite, the modes are the finding kinds of its audit.
3. A row for each gold spec, trap, candidate and test suite.
4. Up to 10 surviving mutants (each spec or suite keeps 3), picked round-robin. Each shows the
   changed code as a diff and, for specs, a witness.
5. What reproduces the run: the command, the time, the versions of Custodes, Python,
   `z3-solver` and pytest, the platform, the random seed, the Z3 time limit, the most mutants
   per function, the minimum kill score, the sandbox mode, and with `--model` the model and
   its samples.

The report has no wall-clock times, so the same inputs and versions give the same bytes,
except for the time. When `SOURCE_DATE_EPOCH` is set (seconds since 1970, the
reproducible-builds convention), the time comes from it, and the whole file is the same. A
value that is not a whole number is a usage error (exit 2).

### 7.7 `custodes mcp`

Runs the MCP stdio server ([4.3](#43-an-ai-coding-agent-loop-in-claude-code-mcp)). It takes no
options. Configure it in your agent as the command `custodes mcp`. It exits 2 when the server is
not available in the installation.

### 7.8 Exit codes

| Code | `audit` | `audit-tests` | `diff` | `disambiguate` | `bench` |
|---|---|---|---|---|---|
| 0 | gate passed | gate passed | proved equivalent | one cluster | gold 1.0 and traps caught; with `--model`: all scored |
| 1 | gate failed | gate failed | inequivalent or undecided | disagreement or no valid candidate | a gold below 1.0 or a missed trap |
| 2 | nothing loaded, usage or internal error | no test file read, usage or internal error | missing file, usage or internal error | LLM unavailable, usage or internal error | usage or internal error; with `--model`: a task not scored |

An unexpected exception prints its traceback, then an `error: internal error: ... this is a bug
in Custodes, please report it with the traceback above` line, and exits 2. If the reader of
stdout goes away (for example `| head -1`), the command prints `error: the output could not be
written: stdout was closed by its reader (broken pipe)` on stderr and exits 2. When stderr goes
into the same closed pipe (`2>&1 | head -1`), that line cannot be written, and the exit code is
still 2.

### 7.9 Configuration (`AuditConfig`)

The command-line options set some fields of `custodes.config.AuditConfig`; the Python API
accepts all of them. The object is immutable and validated.

| Field | Default | CLI option | Meaning |
|---|---|---|---|
| `timeout_ms` | 5000 | `--timeout-ms` | Per-query Z3 timeout (1 to 2³²−1 ms). |
| `random_seed` | 42 | `audit --seed` | Seed for Z3 and the input sampler (0 to 2³²−1). |
| `max_mutants` | 50 | `audit --max-mutants` | Mutants evaluated per function. `0` evaluates none, so the MKS is undefined (library only; the CLI requires at least 1). |
| `dynamic_samples` | 200 | `audit --samples` | Valid inputs sampled in dynamic mode (Engines 2 and 4). The cross-check of a proof uses at most 50 (`custodes.engines.verifier.CROSS_CHECK_SAMPLES`). |
| `min_mks` | 0.85 | `audit --min-mks` | The MKS the gate requires (0 to 1). |
| `exec_timeout_s` | 2.0 | | Wall-clock limit of one sandboxed call, in seconds: a finite number above 0 and at most 31,536,000 (one year, `MAX_EXEC_TIMEOUT_S`). |
| `exec_total_timeout_s` | 120.0 | | Wall-clock limit of one sandbox worker, in seconds; same range. |
| `sandbox_mode` | `None` | `--sandbox-mode` | `None` for the strongest mode of the platform, or `"linux-rlimit"`, `"posix-basic"`, `"subprocess-timeout"` ([8.1](#81-sandbox-modes-by-platform)). A mode stronger than the platform's raises `SandboxModeError` when the sandbox starts. |
| `contract_libraries` | `()` | `--libraries` | Contract libraries whose decorators are read too: `"deal"`, `"icontract"` ([5.5](#55-contracts-written-with-icontract-or-deal)). Stored sorted, without repeats. |
| `exec_memory_mb` | 2048 | | Address-space limit (`RLIMIT_AS`, in `linux-rlimit` mode only) of the worker, 64 to 8,796,093,022,207 (`MIN_EXEC_MEMORY_MB`, `MAX_EXEC_MEMORY_MB`); the bare worker already maps about 250 MB under a locale such as `en_US.UTF-8` (glibc maps its locale archive), about 35 MB under `LANG=C`. |
| `default_int_bound` | 1000 | | Magnitude used to *sample* integers that have no domain bounds. It does not restrict Z3 queries. |
| `quantifier_bound` | 8 | | Range limit of the bounded-quantifier retry (1 to 64). |
| `minimize_witnesses` | `True` | | Ask Z3 for small witnesses. |
| `replay_witnesses` | `True` | | Re-run symbolic witnesses in Python to cross-check them. |

`diff`, `disambiguate` and `bench` use the defaults except `timeout_ms`. The MCP server uses the
defaults except `min_mks`, which each `audit_python_spec` call sets.

A value outside its range is a `pydantic.ValidationError` (`inf` gives "Input should be a finite
number"). `model_copy(update=...)` skips that validation; the sandbox then refuses to start, with
the reason `cannot start the sandbox worker: exec_total_timeout_s=inf is not a number of seconds
above 0 and at most 3.1536e+07 (MAX_EXEC_TIMEOUT_S)`. A function that must run in the sandbox
(dynamic mode) is then `UNKNOWN` with an `IMPL_UNVERIFIED` finding that gives this reason, and
its mutants cannot be classified, so the gate fails. A proof stays `VERIFIED_PROVEN`, with a
`PROOF_UNCHECKED` note that gives the reason.

### 7.10 Determinism

- Z3 runs with a fixed seed (`--seed`, default 42) and a per-query time limit. Each query runs in
  a fresh Z3 context.
- The input sampler's random source is seeded from `--seed` alone; it does not depend on other
  modules in the process, and it writes no files. The sandbox worker sets `PYTHONHASHSEED=0` and
  calls `random.seed(0)` before loading each module.
- Mutants and samples are generated in a fixed order, and reports contain no timestamps. Two
  runs over the same input give identical JSON apart from `elapsed_ms` (checked for this reference:
  two runs of an audit in dynamic mode gave identical JSON; a run with `--seed 7` gave different
  JSON).
- Caveats: inside one long-running process, earlier work was observed to change whether a
  quantified query comes back `UNKNOWN` and which genuine witness is shown (ADR 0010). The cause
  found, definitions that SMT-LIB files parsed earlier left in Z3's main context, is fixed
  (ADR 0019); fresh processes give identical reports. The sandbox's time limits are wall-clock
  limits, so a slow function can time out on a heavily loaded machine, and in an audit a call
  that times out counts as a violation. LLM sampling is not deterministic.

### 7.11 Environment variables

| Variable | Used by | Effect |
|---|---|---|
| `CUSTODES_RUNTIME_CHECK` | the decorators | `1`, `true`, `yes` or `on` at import time turns on runtime contract checks ([4.8](#48-runtime-contract-checking-in-tests)). |
| `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` | `disambiguate`, `bench --model` with Claude models | Credentials (a profile from `ant auth login` also works). |
| `OPENAI_API_KEY` | `disambiguate`, `bench --model` with OpenAI models | Credentials. |
| `COLUMNS` | the terminal report | Width of the text when the output is not a terminal (80 by default). |

## 8. Limits: when not to trust a result

Read this section before you rely on a green result.

**`VERIFIED_BOUNDED` is not a proof.** Symbolic translation covers loop-free bodies built from
assignments, `if`/`elif`/`else`, `return`, `raise` and `assert`. Code with loops, calls to
non-builtin functions (recursion included), list literals or other statements is checked on
sampled inputs only (200 by default). A bug that the samples do not reach is not found.

**The sampler has known gaps.** Sampled strings are printable ASCII and sampled lists have at
most 8 elements, unless the preconditions cannot be met that way (Z3 is then asked again without
these limits). Integers without domain bounds are drawn mostly within ±1000
(`default_int_bound`), plus boundary values and values that Z3 finds for the comparisons in your
preconditions and branch tests. This function has a bug that only shows on lists of 9 or more
elements, and the audit passes:

```python
from custodes import ensures

@ensures("result == len(xs)")
def count(xs: list[int]) -> int:
    n = 0
    for _ in xs:
        n += 1
    if n > 8:
        return n + 1  # a bug that needs a list of 9 or more elements
    return n
```

```console
$ custodes audit long_lists.py
...
Implementation: VERIFIED_BOUNDED (dynamic)
    dynamic because: line 7: loops are not supported (only loop-free code is
    translated symbolically)
    samples: 200 tested, 0 not run, 0 inconclusive
Mutation analysis (dynamic): MKS 1.00 (13/13) meets the threshold 0.85
...
Verdict: PASSED
```

The same applies to mutation analysis in dynamic mode: a mutant that only differs outside the
sampled inputs is counted as undecided, not killed.

**Floats are analysed as real numbers.** Z3 treats `float` as exact real numbers: no rounding,
`inf` or `nan`. Of float overflow, only the `OverflowError` that Python raises when it converts
an `int` of magnitude 2¹⁰²⁴ − 2⁹⁷⁰ or more to `float` is modelled (for example `float(n)`, or
`n * 0.5` with an `int` `n`). A proof about floats holds for real numbers, not for Python floats.
Three things check it against Python: Engine 2 runs the mutants whose verdicts rest on the
abstraction, witnesses are replayed, and Engine 4 cross-checks its proof on up to 50 sampled
inputs. Z3 proves this contract, and the cross-check refutes the proof:

```python
from custodes import ensures, requires

@requires("amount >= 0.0")
@ensures("result * 3 == amount")
def third(amount: float) -> float:
    return amount / 3
```

```console
$ custodes audit split.py
...
Implementation: VIOLATED (dynamic)
    dynamic because: Z3 proved the contract, but running the implementation on
    sampled valid inputs to cross-check the proof contradicts it (the float ->
    Real abstraction)
    samples: 50 tested, 0 not run, 0 inconclusive
    counterexample: amount=2.2250738585072014e-308 ->
    result=7.41691286169067e-309
    failing clause: `result * 3 == amount`
...
Findings (1 critical, 1 warning, 2 info)
    CRITICAL (1)
        CRITICAL  IMPL_VIOLATION  in `third`
            `third` violates postcondition `result * 3 == amount` (line 5) on
            the valid input amount=2.2250738585072014e-308: it returns
            7.41691286169067e-309. Found by running the implementation on 50
            sampled valid inputs to cross-check Z3's proof (see
            PROOF_CONTRADICTED): 2 violate the contract; this is the smallest.
...
    WARNING (1)
        WARNING  PROOF_CONTRADICTED  in `third`
            Z3 proved that `third` satisfies its contract, but running the
            implementation in Python contradicts the proof on the valid input
            amount=2.2250738585072014e-308 (see the IMPL_VIOLATION finding):
            `third` involves `float`, which Z3 analyses as exact real arithmetic
            (ADR 0004), while Python rounds every float operation to an IEEE 754
            double and can overflow to inf or produce nan: the proof holds for
            the real-number abstraction only. Python is the reference semantics,
            so the verdict is VIOLATED.
            location: split.py:6
    INFO (2)
        INFO  FLOAT_ABSTRACTION  in `third`
            `float` values are analysed as exact real numbers (Z3 Real):
            floating-point rounding, inf and nan are not modelled, and of float
            overflow only the OverflowError of converting an `int` of magnitude
            2**1024 - 2**970 or more to `float` is (ADR 0004). Verdicts and
            witnesses about float values hold for this real-number abstraction.
...
Verdict: FAILED
...
```

Only 2 of the 50 samples broke the contract, and an ordinary value breaks it too: in Python,
`third(0.9)` returns `0.3`, and `0.3 * 3` is `0.8999999999999999`. With runtime checks on, that
call fails:

```text
custodes.contracts.ContractViolation: postcondition `result * 3 == amount` of `third` violated (amount=0.9, result=0.3)
```

The cross-check is sampling, so a passing cross-check is not a proof about Python floats: the
relative-tolerance contract of [5.3](#53-patterns-for-strong-postconditions) passes the gate,
yet fails for `5e-324`. Use tolerances for float postconditions and treat every
`FLOAT_ABSTRACTION` note as a reason to test with real values.

**Strings.** Z3 strings hold characters up to U+2FFFF; Python strings go up to U+10FFFF. Results
about `str` hold for strings without the higher characters (`STRING_ABSTRACTION`).

**What is audited.** Only module-level functions with at least one clause, with the supported
types (`int`, `float`, `bool`, `str`, `list` of those). `async def` functions and `dict`,
`tuple`, `None` or class types are load errors. Contracts on methods, on nested functions and
on functions defined inside module-level blocks are not audited; each is a CRITICAL load error
([5.2](#52-what-custodes-reads)), so the gate fails instead of passing without checking them:

```python
from custodes import ensures, requires

@requires("n >= 0")
@ensures("result == n + 1")
def succ(n: int) -> int:
    return n + 1

class Account:
    @requires("amount > 0")
    @ensures("result >= 0")
    def withdraw(self, amount: int) -> int:
        return -amount
```

```console
$ custodes audit mixed.py
Custodes 0.1.0: 1 function audited in 1 file
files: mixed.py
...
File-level errors (1)
    CRITICAL  UNSUPPORTED_SPEC  in `Account.withdraw`
        mixed.py:13: `Account.withdraw`: has a contract (`@requires('amount >
        0')`), but contracts on methods are not audited (Custodes audits
        module-level functions only).  Put the contract on a module-level
        function that holds the logic (the method can call it), or remove it
        location: mixed.py:13

Verdict: FAILED
...
$ echo $?
1
```

`succ` is audited and passes; `Account.withdraw`, which breaks its contract, is not audited, and
the report says so. When a file has only method contracts, nothing is audited and the exit code
is 2.

**Code that changes names at run time.** The symbolic translation assumes that each name in the
body means what the module text says. Module code that can change that makes the function
dynamic (sampled, not proved), with a reason such as ``the module assigns `builtins.abs` (line
5), which can change at run time what `magnitude` or the names it uses refer to``. This is
detected by reading the module text: binding `__builtins__`; calling `globals`, `vars`,
`setattr`, `delattr`, `exec` or `eval` anywhere in the module (and `locals()` at module level);
using `sys.modules`; assigning or deleting an attribute of `builtins`, of `__builtins__`, of a
module-level function (`f.__code__ = ...`), or any dunder attribute. It is a quick screen, not a
proof: code that rebinds names without spelling it out in the module (for example by importing
the module itself) and changes made by other modules are not detected. The cross-check of a
proof can still catch such a change when it alters what the samples return; the
`PROOF_CONTRADICTED` message then says that Custodes' model of the function does not match
what Python runs.

**List parameters can be one object.** Python lets a caller pass the same list for two
parameters (`f(a, a)`). For two list parameters of the same declared type, Engine 4 models
this, so a proof also holds for such calls. A counterexample that needs it says so, and it is
not replayed, because the sandbox passes every input as a separate value (`alias.py`):

```python
from custodes import ensures

@ensures("result == len(ys)")
def extend_and_count(xs: list[int], ys: list[int]) -> int:
    xs += ys
    return len(ys)
```

```console
$ custodes audit alias.py
...
Implementation: VIOLATED (symbolic)
    counterexample: xs=[0], ys=[0] -> result=2
    note: with `xs` and `ys` the same list object; the sandbox passes every
    input as a separate value, so this counterexample is not replayed
    failing clause: `result == len(ys)`
...
```

When `ys` is the same list as `xs`, `xs += ys` makes `ys` grow too. Lists of different element
types (`list[int]` and `list[float]`) are still assumed to be different objects.

**Z3 can be undecided.** Nonlinear arithmetic, quantifiers and some sequence formulas can make
Z3 answer `UNKNOWN`. `UNKNOWN` never passes, so the cost is a failed gate, not a false pass.
Z3's time limit is not a hard wall clock: rare nonlinear real queries can run longer than it.

**Bounded quantifier retries.** A witness found with quantifier ranges limited to 8 indices is
real. The absence of one is not a proof and is reported as `UNKNOWN`.

**Proof by induction is out of reach.** Z3 cannot prove some equivalences that need induction,
for example "all pairs are sorted" against "adjacent pairs are sorted". Such specs are reported
`UNKNOWN`, not equivalent.

**Custodes cannot judge intent.** A precise, strong contract can still describe the wrong
behaviour. A contract copied from the code passes every check. Compare with independently
written specs, ask the requirement's owner the questions that `diff` and `disambiguate` produce,
and review the contract text.

**SMT-LIB2: Custodes' convention only.** Raw verification conditions from Dafny, Verus or Lean
(with uninterpreted functions, datatypes or `declare-sort`) are not accepted; a translation step
would be needed and has not been built.

**How the sandbox runs your code.** Engines 2 and 4 write the module (the original or a mutant)
to a temporary copy and import it there as a module named `__custodes_target__`, so an
`if __name__ == "__main__":` block does not run. The module stays in `sys.modules` while its
functions are called, so `pickle`, `copy` and `typing.get_type_hints` find its classes. The
copy holds the text as Custodes decoded it; an encoding declaration (`# -*- coding: latin-1
-*-`) is rewritten to UTF-8, so the copy runs the same characters as the original file. Imports
work as they would for the file itself:

- A module that is not in a package is imported from its own directory, which is also the
  working directory, as for `python path/to/module.py`.
- A module inside a package (directories that hold an `__init__.py` and have identifier names)
  is loaded as `python -m pkg.mod`, run from the package root, would load it: relative imports
  (`from .rates import rate`) and imports of its own package work. The module's own directory
  is on `sys.path` too, after the package root, and it is the working directory. A directory
  without `__init__.py` (a namespace package) counts as a plain directory, so relative imports
  there fail with an `import failed` error.
- Through the MCP tools there is no file: the module runs in a scratch directory.

User code sees real standard streams: `sys.stdin` reads nothing, and `sys.stdout` and
`sys.stderr` write to `/dev/null` (they have `.buffer` and `.fileno()`). The jobs of one worker
process share interpreter state: modules imported from outside the module's directories,
`os.environ`, and changes to `builtins`. A module that rebinds a builtin (`builtins.str = int`)
can therefore break later jobs of the same worker, for example its mutants. The worker's own
reporting does not use the patched names, so it cannot be corrupted that way.

**The sandbox is not a security boundary.** Engines 2 and 4 run your implementation and its
mutants in a worker process with a per-call timeout, an overall time limit, memory and CPU
limits where the platform has them ([8.1](#81-sandbox-modes-by-platform)), and no core dumps. It
has **no filesystem or network isolation**. Code under audit can
read and write your files and use the network. Never audit untrusted code, and never let an
agent send untrusted code to the MCP tools. (Reading a spec never runs it: files are parsed with
`ast` or an s-expression reader.)

**The LLM features need keys and are not deterministic.** `disambiguate` and `bench --model` need
the `[llm]` extra, credentials and network access; two runs can give different candidates. They
have been tested with fake clients and the real SDKs against a local fake transport, not against
the live APIs.

### 8.1 Sandbox modes by platform

Custodes needs Python 3.11 or later. The full test suite runs on Linux with Python 3.11 to 3.15;
CI also runs the portable tests and the commands on macOS and Windows. Reading code (contracts,
SMT-LIB2, test files) and every Z3 query work the same on every platform. Running code does not:
each platform has its own *sandbox mode* (ADR 0024).

| Mode | Platform | Memory | CPU time | Per-call time-out | Processes the code started |
|---|---|---|---|---|---|
| `linux-rlimit` | Linux | `RLIMIT_AS` (`exec_memory_mb`, `--memory-mb`) | `RLIMIT_CPU` | a `SIGALRM` interrupts the call | the process group is killed, then the processes that left it are found by a token in their environment (`/proc`) |
| `posix-basic` | macOS and other POSIX systems | none (macOS ignores `RLIMIT_AS`) | `RLIMIT_CPU` | a `SIGALRM` interrupts the call | the process group is killed |
| `subprocess-timeout` | Windows | none | none | a timer thread interrupts Python code; a call blocked in a system call is ended with its worker by the watchdog | the run's job object is closed, which ends every process in it (`taskkill /T /F` if no job object could be made) |

In every mode, every call, worker and test run has its wall-clock limit, and a call that runs
over it is a time-out, never a pass. `--sandbox-mode` (or `AuditConfig.sandbox_mode`) selects a
weaker mode than the platform's, for example to see on Linux what a Windows user gets. A stronger
one is refused, never quietly replaced.

A report that ran code names the mode in its `sandbox` field, and `warnings` lists, one fixed
sentence each, what the mode does not protect against that `linux-rlimit` does:

```json
"sandbox": {
  "mode": "posix-basic",
  "memory_limit": false,
  "cpu_limit": true,
  "process_cleanup": "process-group",
  "warnings": [
    "no memory limit: code that allocates without bound is stopped only by the time limits",
    "processes that user code starts and that leave its process group (a new session, a double fork) are not ended"
  ]
}
```

The terminal report prints these warnings above the verdict, and the one-line summary of
`--output` adds `sandbox: posix-basic (2 warnings)`; in `linux-rlimit` mode neither appears.
SARIF has the same object in `runs[0].properties.custodes.sandbox` and one
`toolExecutionNotifications` entry at level `warning` per warning. A weaker mode never changes a
verdict by itself, but code that exhausts memory where there is no memory limit can slow the
machine down until a time limit stops it.

## 9. Troubleshooting and FAQ

**"error: nothing was audited: 1 load error (listed in the report)" and exit code 2.** Nothing
could be loaded. Read the `File-level errors` section above it. Three real examples, from three
separate runs:

```console
$ custodes audit nosuch.py
...
    CRITICAL  UNSUPPORTED_SPEC  in `<file>`
        nosuch.py: no such file or directory: `nosuch.py`
...
$ custodes audit examples/withdraw.py --fn deposit
...
    CRITICAL  UNSUPPORTED_SPEC  in `deposit`
        no spec'd function `deposit` in examples/withdraw.py
...
$ custodes audit codes.py
...
    CRITICAL  UNSUPPORTED_SPEC  in `is_internal`
        codes.py:5: `is_internal`: invalid ensures clause: unsupported call
        `code.startswith` (in `result == code.startswith('X')`, column 10)
...
```

The first is a wrong path, the second a `--fn` name that does not exist, the third a construct
outside the clause language ([5.1](#51-the-clause-language)); `codes.py` had the postcondition
`result == code.startswith('X')` on line 5. If other files loaded, the same errors fail the gate with exit
code 1 instead.

**Other load errors you may see.** The messages, as the JSON report and the failure reasons give
them:

```text
unsupported.py:5: `count_keys`: unsupported type `dict[str, int]` for parameter `d`
unsupported.py:10: `no_annotation`: missing type annotation for return type of `no_annotation`
unsupported.py:14: `sort_list`: invalid ensures clause: unsupported function `sorted` (in `result == sorted(xs)`, column 10)
```

The first is a `dict` parameter, the second a function without a return annotation, the third a
call to `sorted` in a clause.

**The audit passed but checked nothing.** `warning: no spec'd function found in 1 file; nothing
was checked (are these the right paths?)`. The paths contain no module-level function with a
contract. Check the paths. (A contract on a method or a nested function is not this case: it is
a load error, see [5.2](#52-what-custodes-reads).)

**Exit code 2 with a "Usage:" message.** An option is wrong. For example:

```console
$ custodes audit examples/withdraw.py --min-mks 1.5
Usage: custodes audit [OPTIONS] {PATH}...
Try 'custodes audit --help' for help.

Error: Invalid value for '--min-mks': Input should be less than or equal to 1
$ echo $?
2
```

Other examples: `custodes diff` with a missing file (`Error: Invalid value for 'FILE_B': file
'examples/nothing.py' does not exist.`), `bench --samples 3` without `--model` (`--samples needs
--model`), `bench --model ... --evaluate-traps` (`--evaluate-traps cannot be combined with
--model`), `bench --suite nosuch` (`error: unknown benchmark suite 'nosuch' (available:
starter)`).

**`diff` says "must contain exactly one spec'd function".** A file has several functions with
contracts. Pass `--fn NAME`.

**The LLM commands exit 2 at once.** They need the `[llm]` extra and credentials. The messages
say what is missing:

```text
error: No Anthropic credentials found: set the ANTHROPIC_API_KEY environment variable (or sign in with `ant auth login`) to use Claude models.
error: No usable OpenAI credentials: set the OPENAI_API_KEY environment variable to use OpenAI models (...)
error: No LLM provider for model 'llama-3': supported model-name prefixes are 'claude', 'gpt', 'o1', 'o3', 'o4' (for example 'claude-opus-5-5').
```

**A check is `UNKNOWN` and the gate fails.** Try, in this order:

1. Raise the time limit: `--timeout-ms 20000`. CI machines are often slower than yours.
2. Add realistic domain bounds with `@spec_meta(domain_bounds=...)`.
3. Simplify the clause: split it, avoid nonlinear terms (a variable times a variable), avoid
   nested quantifiers.

**`IMPL_UNVERIFIED` / "the implementation is not verified (unknown)".** Engine 4 found no
violation but also no conclusive evidence. Common causes: the module fails to load in the sandbox
(an import that is not available, top-level code that fails or does not finish), the sampler
found no valid input, or the postconditions could not be evaluated within the evaluator's
resource limit. The finding's message and the `dynamic because:` line say which. A call that
does not finish within the per-call limit (2 s by default) is not in this list: it makes the
implementation `VIOLATED`, with `note: timed out (call did not finish within 2 s)`.

**My function uses a loop; can I get a proof?** Not for the loop itself: loops are always checked
by sampling. You can still get a strong result: a high MKS from dynamic mutation analysis, and
realistic domain bounds so that the samples cover the inputs that matter.

**Why is a mutant "equivalent"?** Z3 proved that it returns the same as the original on every
valid input (for example `amount < 100` → `amount <= 100` in `fee`, because `100 // 20` is 5).
Equivalent mutants are not counted. Many of them can mean dead code under your preconditions or
bounds ([5.4](#54-common-mistakes-and-how-custodes-reports-them)).

**A surviving mutant looks correct.** Check the implementation line first. If the implementation
is `VIOLATED`, a "survivor" can be a correct program that differs from the wrong original; the
report says so under the surviving mutants. Fix the violation and audit again
([4.3](#43-an-ai-coding-agent-loop-in-claude-code-mcp)).

**A proof was turned into `VIOLATED`.** Z3 proved the contract, but running the code on a
sampled input broke it; a `PROOF_CONTRADICTED` warning says why. With `float` values this is the
real-number abstraction: use a tolerance ([5.3](#53-patterns-for-strong-postconditions)). With a
call that timed out, the input may only need more time than the per-call limit. If no
abstraction explains it, Custodes' model of the function does not match what Python runs;
please report it.

**The terminal output wraps strangely.** Without a terminal, the report is 80 columns wide; set
`COLUMNS` (for example `COLUMNS=120`) or use `--format json`.

**How long does an audit take?** A small loop-free function takes about a second end to end:
`custodes audit examples/withdraw.py` took 1.0 s, including the start of Python and the
sandbox run that cross-checks the proof. Dynamic mode, quantifiers and Z3 timeouts (5 s each by
default) add time. On the shared, loaded development machine, with 4 jobs, `custodes bench`
took 29.7 s and `custodes bench --evaluate-traps` 87.6 s in the runs for this reference.

**Can I run Custodes on code from the internet, or let an agent run arbitrary code through it?**
No. The sandbox is not a security boundary ([section 8](#8-limits-when-not-to-trust-a-result)).

## 10. Other documents

| Document | Contents |
|---|---|
| [`README.md`](../README.md) | Short overview, quickstart and reference. Its [Development](../README.md#development) section has the commands for working on Custodes itself (tests, type checks, lint). |
| [`docs/MANUAL.md`](MANUAL.md) | The guide; start there. Why Custodes exists, a quick start, one section per problem it catches, comparing specs, Custodes with AI coding agents such as Claude Code ([chapter 6](MANUAL.md#6-custodes-with-ai-coding-agents): the plugin, `CLAUDE.md` rules, an audit hook, reviewing an agent's pull request, catching contract changes), CI, runtime checks, the Python API, SMT-LIB2, RLVR, reading a report, limits and common problems. Its files are in [`docs/examples/`](examples/). |
| [`docs/USAGE.md`](USAGE.md) | Runtime checks, the Python API, scoring benchmark candidates, custom suites. |
| [`docs/ARCHITECTURE.md`](ARCHITECTURE.md) | The engineering contract: layers, module APIs and the exact semantics of every query. |
| [`docs/adr/`](adr/) | Decision records, including every deliberate deviation from `SPECS.md` (for example ADR 0009 for the CI gate, ADR 0012 for the reward, ADR 0013 for exit codes, ADR 0014 for the sampler, ADR 0015 for the MCP server, ADR 0018 for the name and the distribution). |
| [`SPECS.md`](../SPECS.md) | The product specification. |
| [`CHANGELOG.md`](../CHANGELOG.md) | User-visible changes per version. |
| [`src/custodes/bench/datasets/README.md`](../src/custodes/bench/datasets/README.md) | The benchmark suite format and the rules of the self-test. |
| [`examples/`](../examples/) | The shipped examples of [3.4](#34-the-shipped-examples). |
| [`action.yml`](../action.yml) | The reusable GitHub Action of [4.2](#42-a-ci-gate-in-github-actions-with-sarif-code-scanning). |
| [`plugins/custodes/`](../plugins/custodes/) | The Claude Code plugin of [4.3](#43-an-ai-coding-agent-loop-in-claude-code-mcp): the MCP server configuration and the `audit-specs` skill. |
| [`CONTRIBUTING.md`](../CONTRIBUTING.md) | How to set up, test and submit a change, and how a release is made. |
| [`SECURITY.md`](../SECURITY.md) | How to report a vulnerability, and what the sandbox does and does not protect against. |
| [`CITATION.cff`](../CITATION.cff) | How to cite Custodes. |
| [`LICENSE`](../LICENSE) | The Apache License 2.0, verbatim; the README's [License](../README.md#license) section names the two files that keep their own terms. |
| [`NOTICE`](../NOTICE) | The copyright notice that redistributions keep (section 4(d) of the license). |
