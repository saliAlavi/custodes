# Custodes manual

*Quis custodiet ipsos custodes?* Who guards the guards?

Tests and contracts guard your code: they are supposed to fail when the code is wrong. But
nothing checks the guards. A test with no assertion, or with an assertion that is always true,
stays green whatever the code does. A *contract*, a statement of what a function must do, can
say so little that every program keeps it. Custodes checks the guards. Would your tests notice
a bug? Does your contract say anything, would it catch a wrong program, does the code keep it,
and does it mean the same as another version of it?

This manual is for Python developers. You do not need to know anything about formal
verification. Each section starts with a situation where something goes wrong, then shows a
small file and what Custodes says about it. Every output in this manual is real. A test runs
each command shown here and checks that the output matches the page. Long reports are shortened:
a line `...` marks lines left out, so your terminal shows more than the page.
[Section 8](#8-reading-a-report) shows one report in full.

**How to read it.** Read [section 1](#1-why-custodes-exists) (two minutes) to see whether you
need Custodes, then do the [quick start](#2-quick-start) (five minutes). If you have tests and
no contracts, [2.4](#24-check-your-tests) is the place to start. After that, go to what you
need:

- [section 4](#4-what-custodes-catches) for the problems Custodes finds;
- [section 6](#6-custodes-with-ai-coding-agents) if an AI agent such as Claude Code writes your
  code;
- [section 7](#7-custodes-in-your-workflow) for CI, your test suite and other ways to use it.

Every option, status and rule is in the [reference](REFERENCE.md).

## Contents

1. [Why Custodes exists](#1-why-custodes-exists)
2. [Quick start](#2-quick-start)
3. [Contracts in five minutes](#3-contracts-in-five-minutes)
4. [What Custodes catches](#4-what-custodes-catches)
5. [Comparing and clarifying specs](#5-comparing-and-clarifying-specs)
6. [Custodes with AI coding agents](#6-custodes-with-ai-coding-agents)
7. [Custodes in your workflow](#7-custodes-in-your-workflow)
8. [Reading a report](#8-reading-a-report)
9. [Can you trust a green result?](#9-can-you-trust-a-green-result)
10. [Common problems](#10-common-problems)
11. [Glossary](#11-glossary)
12. [Where to go next](#12-where-to-go-next)

---

## 1. Why Custodes exists

### 1.1 The problem: a contract that checks nothing

You ask an AI coding agent to add a discount function and to make sure it is correct. It comes
back with the code, a contract, and good news: the contract verifies. The contract says:

<!-- excerpt: docs/examples/quickstart/1_weak/discount.py -->
```python
@requires("price >= 0")
@requires("0 <= percent <= 100")
@ensures("result >= 0")
@ensures("result <= price")
def apply_discount(price: int, percent: int) -> int:
```

The `@requires` lines are the *preconditions*: what a caller must pass in. The `@ensures` lines are
the *postconditions*: what the function promises about its result. Together they are its *contract*,
also called its *spec*. In words: give it a price that is not negative and a percentage from 0 to
100, and the result is between 0 and the price. That sounds right. Now ask one question: would this
contract notice if the function returned 0 for every price, and gave everything away? It would not,
because 0 is between 0 and the price. Neither would it notice a function that ignored the discount
and returned the full price.

"Verified" means that the code does what the contract says. It says nothing about whether the
contract says what you need. A contract that says almost nothing is easy to verify, and easy to
write by accident. This happens in several ways:

- An agent told to "make verification pass" can make the contract weaker instead of making the
  code right. Its pull request is green.
- A precondition can be so strict that no input meets it. Then every implementation counts as
  correct, including a wrong one.
- A postcondition can repeat what the inputs already guarantee, so it holds whatever the function
  returns.
- Two people can turn one requirement into two contracts that disagree at the edge. "Free
  shipping for orders of 50 or more" becomes `total >= 50` in one and `total > 50` in the other.
- A model that is rewarded for writing specs that verify learns to write specs that say nothing.

In each case every check is green, and the contract that was supposed to guard the code guards
nothing.

### 1.2 The idea: test the tests

You test a smoke alarm with a little smoke, not by checking that it is quiet. Custodes does the
same for contracts:

- **It plants small bugs and watches whether the contract notices.** It makes copies of your
  function with one deliberate mistake each, such as `return 0`, `<` changed to `<=`, or a
  constant off by one. A good contract rejects each of them. One that survives is a bug your
  contract would let through.
- **It checks whether the contract says anything at all.** Can any input meet the
  preconditions? Do the postconditions limit the result? Do the clauses contradict each other?
- **It checks the code against the contract.** It proves the code correct for every allowed
  input when it can, and otherwise runs it on many sample inputs.
- **It compares two contracts.** It either proves that they mean the same, or shows an input on
  which they differ.

Every problem comes with a concrete example, such as "for `price=1, percent=0` the contract
accepts both 1 and 0", or, when Custodes has proved that no example can exist (no input is
allowed at all), with the clauses to blame. You do not have to take the verdict on trust.
Custodes runs on your machine, needs no network or account for these checks, and gives the same
answer every time for the same files and options. (A check close to its time limit can come out
undecided on a much slower machine; [section 10](#10-common-problems) shows what to do.)

### 1.3 What Custodes checks

| Question | What goes wrong if nobody asks it | Section |
|---|---|---|
| Would the tests notice a bug? | A test with no assertion, or one that passes whatever the code returns, stays green while the code is wrong. | [2.4](#24-check-your-tests), [7.6](#76-check-that-your-tests-can-catch-bugs) |
| Does the contract say anything? | A precondition no input meets, or a postcondition that is always true: every implementation passes. | [4.1](#41-a-precondition-that-no-input-can-meet) to [4.3](#43-clauses-that-contradict-each-other) |
| Would it catch a wrong program? | The contract accepts wrong code, like `return 0` above. | [4.4](#44-a-contract-too-weak-to-catch-bugs), [4.5](#45-a-contract-that-allows-more-than-one-answer) |
| Does the code keep it? | The code is wrong on an input that no test tried. | [4.6](#46-code-that-breaks-its-own-contract) |
| Can a clause crash, or add nothing? | A clause fails on an empty list, or only repeats another clause. | [4.7](#47-clauses-that-can-crash-and-clauses-that-add-nothing) |
| Do two contracts mean the same? | An old and a new version disagree on an edge case that nobody noticed. | [5.1](#51-did-the-meaning-change-compare-two-specs) |
| Where is a requirement ambiguous? | Everyone codes a different reading of the same sentence. | [5.2](#52-find-the-ambiguity-in-a-requirement) |

You can run these checks in four ways:
- from the command line (`custodes audit`, `custodes diff`, `custodes audit-tests`);
- in CI, with the problems marked on the pull request ([7.1](#71-block-weak-contracts-in-ci));
- from an AI coding agent ([6.3](#63-the-agents-loop-audit-fix-repeat));
- from your own Python code ([7.3](#73-use-custodes-from-python)).

### 1.4 Who it is for

- **You have tests and want to know whether they are worth anything.** That holds most of all
  for tests that an AI agent wrote. Custodes finds the tests that cannot fail, and it runs your
  tests against deliberate bugs to show which ones they would let through
  ([2.4](#24-check-your-tests)). You need no contracts for this.
- **You do not write contracts yet.** A contract is a few lines that state a rule, like a test
  that covers every input at once. Custodes proves that the code follows the rule, or gives you
  the exact input where it does not. In [4.6](#46-code-that-breaks-its-own-contract), free
  shipping fails at exactly 50.00, a case that tests at 30 and 80 would miss.
- **You use AI coding agents** such as Claude Code. The agent writes code and contracts, and it
  stops when its checks pass, which a contract that says little makes easy. With Custodes, the
  agent audits its own contracts while it works and fixes what is weak
  ([6.3](#63-the-agents-loop-audit-fix-repeat)), and before you merge you see whether its
  contracts mean anything ([6.7](#67-review-an-ai-agents-pull-request)).
  [Section 6](#6-custodes-with-ai-coding-agents) shows the setup.
- **You maintain CI.** You want the build to fail when a contract is empty, weak or broken
  ([7.1](#71-block-weak-contracts-in-ci)).
- **You write contracts yourself.** You want to see which cases your contract leaves open, with
  an example of each ([4.4](#44-a-contract-too-weak-to-catch-bugs)). With a switch, your tests
  can also check the contracts on every call
  ([7.2](#72-check-contracts-while-your-tests-run)).
- **You review or change specs.** You want to know whether a new version means the same as the
  old one ([5.1](#51-did-the-meaning-change-compare-two-specs)).
- **You train or evaluate models that write specs.** You need a reward that a spec which says
  nothing cannot earn ([7.5](#75-train-and-evaluate-models-that-write-specs)).
- **You work with SMT solvers.** Your specs are SMT-LIB2 files
  ([7.4](#74-specs-written-in-smt-lib2)).

**What Custodes is not.**
- It does not replace your tests. It tells you whether they would catch a bug.
- It cannot tell whether a contract is the *right* one for your requirement. It can tell whether
  the contract is empty, weak, consistent, and kept by the code. A contract copied from the code
  passes every check, and only says "the code does what the code does".
- It reads typed Python functions over `int`, `float`, `bool`, `str` and lists of these
  ([3.2](#32-what-you-can-write-in-a-clause)), and SMT-LIB2 files.

## 2. Quick start

### 2.1 Install

You need Python 3.11 or newer, on Linux, macOS or Windows. On macOS and Windows, the code that
Custodes runs (your implementation, its mutants, your tests) has fewer limits than on Linux. The
report then says which ones it lacks ([reference 8.1](REFERENCE.md#81-sandbox-modes-by-platform)).

```bash
pip install custodes
```

**Custodes is not on PyPI yet.** Until its first release is published, install it from GitHub
instead: `pip install git+https://github.com/saliAlavi/custodes`. The rest of this manual is
written for the published package.

That is everything this manual needs, except the two features that ask an LLM for help
([5.2](#52-find-the-ambiguity-in-a-requirement) and part of
[7.5](#75-train-and-evaluate-models-that-write-specs)), and pytest, which runs your tests in [2.4](#24-check-your-tests),
[7.2](#72-check-contracts-while-your-tests-run) and [7.6](#76-check-that-your-tests-can-catch-bugs)
(`pip install pytest`). Other ways to install, such
as `uv tool install` or `pipx`, are in [Reference 3.1](REFERENCE.md#31-install).

Every file this manual shows is in the repository, under
[`docs/examples/`](examples/). To run the examples exactly as shown, clone it and work from its
root:

```bash
git clone https://github.com/saliAlavi/custodes.git
cd custodes
python -m venv .venv && source .venv/bin/activate
pip install -e .
```

### 2.2 Your first audit

An AI coding agent wrote this function, together with a *contract*: the `@requires` lines say
what a caller must pass in, and the `@ensures` lines say what the function promises about its
return value, `result`. ([Section 3](#3-contracts-in-five-minutes) explains contracts.)

<!-- file: docs/examples/quickstart/1_weak/discount.py -->
```python
from custodes import ensures, requires


@requires("price >= 0")
@requires("0 <= percent <= 100")
@ensures("result >= 0")
@ensures("result <= price")
def apply_discount(price: int, percent: int) -> int:
    """The price in cents after a percentage discount, rounded down to whole cents."""
    return price - price * percent // 100
```

The contract says that the discounted price is between 0 and the original price. That sounds
right, and the code really does keep that promise, so a tool that only checks the code against
its contract would report "verified".
Now ask Custodes:

<!-- cwd: docs/examples/quickstart/1_weak -->
```console
$ custodes audit discount.py
...
Implementation: VERIFIED_PROVEN (symbolic)
...
Mutation analysis (symbolic): MKS 0.38 (3/8) is below the threshold 0.85
...
        M001 [return, symbolic] line 10: `return price - price * percent // 100`
        -> `return 0`
...
            witness: price=1, percent=0 -> reference=1, mutant=0
...
Verdict: FAILED
    - `apply_discount`: mutation kill score 0.38 is below the minimum 0.85
$ echo $?
1
```

Three lines tell the story:

- `Implementation: VERIFIED_PROVEN` says the code keeps its contract. Custodes *proved* this for
  every allowed input, not just a few test values; `(symbolic)` means it was decided by logic,
  not by running samples. This is all a tool that only checks the code would tell you.
- `MKS 0.38 (3/8)` is the surprise. Custodes made 8 small, deliberate bugs in the code, called
  *mutants*, and checked whether the contract rejects each one. It rejected only 3. The other 5
  are wrong programs that the contract would also call correct. The *kill score* (MKS) is the
  share it catches: 0.38 here, and Custodes asks for at least 0.85 by default.
- `M001 ... -> return 0` is one of the 5 survivors: a function that makes everything free.
  `[return, symbolic]` says that it changes a return value and was judged by logic. Its
  *witness* is a concrete case: with `price=1, percent=0`, the real code (the `reference`)
  returns 1, the mutant returns 0, and the contract accepts both.

So the contract would not notice if the function gave everything away. The verdict is `FAILED`
and the exit code is 1, so in CI this stops the merge.

### 2.3 Make the contract say what you mean

The docstring states the actual rule: the price after the discount, rounded down to whole cents.
Write that rule as the postcondition, in place of the two loose bounds. Write it from the
requirement, not by copying the code: a contract copied from the code agrees with the code, bugs
included ([section 9](#9-can-you-trust-a-green-result) shows this very function passing every
check with a copied contract).

<!-- excerpt: docs/examples/quickstart/2_exact/discount.py -->
```python
@requires("price >= 0")
@requires("0 <= percent <= 100")
@ensures("result == price * (100 - percent) // 100")
```

<!-- cwd: docs/examples/quickstart/2_exact -->
```console
$ custodes audit discount.py
...
Implementation: VIOLATED (symbolic)
    counterexample: price=1, percent=1 -> result=1
...
Verdict: FAILED
...
```

Custodes has found a real bug. A 1% discount on a price of 1 cent leaves 0.99 cents, which the
docstring says to round down to 0. The code rounds the *discount* down instead (1% of 1 cent
becomes 0 cents) and so charges the full cent. The `counterexample` line is that exact input. The
weak contract could never have shown this, because it accepted both answers.

Either the code or the docstring is wrong. Here the docstring is the requirement, so fix the
code:

<!-- excerpt: docs/examples/quickstart/3_fixed/discount.py -->
```python
    return price * (100 - percent) // 100
```

<!-- cwd: docs/examples/quickstart/3_fixed -->
```console
$ custodes audit discount.py
...
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: running it on 50 sampled valid inputs agrees with the proof
Mutation analysis (symbolic): MKS 1.00 (11/11) meets the threshold 0.85
...
Findings: none

Verdict: PASSED
$ echo $?
0
```

Now the code is proved to follow the rule. Custodes also ran it on 50 sample inputs to confirm
the proof, and every one of the 11 deliberate bugs is caught.

> **In short:** a contract can pass verification and still accept wrong code. Custodes measures
> whether your contract would catch real mistakes, and once it is precise, it checks the code
> against it.

[Section 8](#8-reading-a-report) explains the rest of the report.

### 2.4 Check your tests

You need no contract for this. Say an AI agent wrote three tests for `apply_discount`, and
pytest passes them all:

<!-- excerpt: docs/examples/test_audit/1_agent_tests/test_pricing.py -->
```python
def test_discount_runs():
    apply_discount(1000, 10)


def test_a_bad_percent_is_handled():
    try:
        apply_discount(1000, 150)
    except Exception:
        pass


def test_the_discount_lowers_the_price():
    assert apply_discount(1000, 10) <= 1000
```

`custodes audit-tests` reads them without running them:

<!-- cwd: docs/examples/test_audit/1_agent_tests -->
```console
$ custodes audit-tests test_pricing.py
Custodes 0.1.0 audit-tests: 3 tests in 1 file

Findings (2 critical, 1 high, 0 warning, 0 info)
    CRITICAL (2)
        CRITICAL  NO_ASSERTIONS  in `test_pricing.py::test_discount_runs`
...
        CRITICAL  NO_ASSERTIONS  in
        `test_pricing.py::test_a_bad_percent_is_handled`
...
    HIGH (1)
        HIGH  BROAD_EXCEPTION_SWALLOW  in
        `test_pricing.py::test_a_bad_percent_is_handled`
...
Verdict: FAILED
...
$ echo $?
1
```

The first two tests pass whatever `apply_discount` returns. The third one looks fine. To see
whether it is, give Custodes the code under test with `--target`. Custodes then changes the code
in small ways, one at a time (each changed copy is a *mutant*), and runs the tests against each
one. Here the first two tests have been fixed to assert on real results:

<!-- cwd: docs/examples/test_audit/2_real_asserts -->
```console
$ custodes audit-tests test_pricing.py --target pricing.py
...
        score: 0.74 (17 killed, 6 survived, 0 unknown of 23 mutants) is below
        the minimum 0.85
        Surviving mutants (5 of 6)
            M003 [relational] line 3: `percent < 0` -> `percent <= 0`
...
Verdict: FAILED
...
```

Six mutants *survived*: the tests still pass with those bugs in the code. With `percent <= 0`, a
0% discount raises an error, and no test tries 0. [Section 7.6](#76-check-that-your-tests-can-catch-bugs)
adds the missing tests until every mutant is caught. It also shows how to run this in CI on
only what a pull request changed, and how an AI agent uses it to check its own tests.

> **In short:** a green test suite proves only that the tests pass. `custodes audit-tests`
> shows the tests that cannot fail, and the bugs that the rest would let through.

## 3. Contracts in five minutes

This is all you need to write the contracts in this manual. The full language is in
[Reference 5.1](REFERENCE.md#51-the-clause-language).

### 3.1 Preconditions and postconditions

A contract is a set of rules, called *clauses*, written as decorators on a function. Each clause
is a Python expression in a string.

- `@requires("...")` is a **precondition**: what the caller must make true before calling. It
  can use the parameters.
- `@ensures("...")` is a **postcondition**: what the function promises afterwards. It can use
  the parameters and `result`, the value the function returns.

<!-- file: docs/examples/contracts/withdraw.py -->
```python
from custodes import ensures, requires


@requires("balance >= 0")
@requires("amount > 0")
@ensures("implies(amount <= balance, result == balance - amount)")
@ensures("implies(amount > balance, result == balance)")
def withdraw(balance: int, amount: int) -> int:
    """Take `amount` out of `balance`, or keep the balance if it does not cover the amount."""
    if amount <= balance:
        return balance - amount
    return balance
```

Read it aloud: *the caller passes a balance of at least 0 and an amount above 0. If the balance
covers the amount, the result is the balance minus the amount. If not, the result is the
balance, unchanged.* `implies(a, b)` means "if `a`, then `b`". It is how you write a rule that
applies only in some cases. Here there is one clause per case, and together they fix exactly one
right answer for every input.

An input that meets every precondition is a **valid input**. Custodes checks the postconditions
for valid inputs only; what happens on other inputs is the caller's problem.

<!-- cwd: docs/examples/contracts -->
```console
$ custodes audit withdraw.py
...
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: running it on 50 sampled valid inputs agrees with the proof
Mutation analysis (symbolic): MKS 1.00 (8/8) meets the threshold 0.85
...
Verdict: PASSED
```

This is what a good contract looks like to Custodes. The code is proved to keep it, and each of
the 8 deliberate bugs is caught.

The decorators do nothing when your program runs: they return your function unchanged and only
record the contract for Custodes. So they cost nothing in production. To have them checked on
every call while your tests run, see [7.2](#72-check-contracts-while-your-tests-run).

Your module imports `custodes`, so Custodes must be installed wherever the module runs. If it
should not be a dependency of your program, write the clauses in the docstring instead (lines
that start with `requires:` and `ensures:`), or use the optional import that
[Reference 5.2](REFERENCE.md#52-what-custodes-reads) shows. `@invariant("...")` is also
accepted, and is treated exactly like `@ensures`
([Reference 5.1](REFERENCE.md#51-the-clause-language)).

### 3.2 What you can write in a clause

**Types.** Every parameter and the return value need a type annotation: `int`, `float`, `bool`,
`str`, or a list of one of these, such as `list[int]`.

**Expressions.** A clause can use:
- arithmetic: `+ - * / // %`, and `**` with a small literal exponent such as `x ** 2`;
- comparisons, including chains such as `0 <= i < len(xs)`, and `in` / `not in`;
- `and`, `or`, `not`, `implies(a, b)` ("if a, then b"), `iff(a, b)` (both or neither),
  `xor(a, b)` (exactly one) and `x if c else y`;
- `len`, `abs`, `min`, `max`, `int`, `float` and `bool`;
- indexing (`xs[i]`, `s[0]`);
- module-level constants (`MAX_FEE`).

**Rules over every element of a list.** `forall("i", lo, hi, body)` says that `body` holds for
every `i` from `lo` up to, but not including, `hi`. `exists("i", lo, hi, body)` says that it
holds for at least one such `i`:

<!-- excerpt: docs/examples/contracts/largest.py -->
```python
@requires("len(xs) > 0")
@ensures("forall('i', 0, len(xs), result >= xs[i])")
@ensures("exists('i', 0, len(xs), result == xs[i])")
def largest(xs: list[int]) -> int:
```

In words: the result is at least as large as every element, and it is one of the elements.

**A clause that crashes does not hold.** `xs[0] > 0` is false for an empty list, because
`xs[0]` raises an error. Guard it: `implies(len(xs) > 0, xs[0] > 0)` checks `xs[0]` only when the
list is not empty. ([4.7](#47-clauses-that-can-crash-and-clauses-that-add-nothing) shows what
Custodes reports.)

**Not supported:** method calls such as `s.startswith("x")`, calls to your own functions or
`sorted`, slices, list literals and comprehensions. Custodes says which construct it cannot
read. That function is then not audited, and the error fails the CI gate
([section 10](#10-common-problems) shows the message).

Custodes reads clauses with Python's own parser and never runs them with `eval`.

### 3.3 How Custodes checks a contract

Custodes answers its questions in two ways, and every report says which one it used.

- **It proves.** Custodes turns the contract, and the function body when it can, into logic for
  Z3, a solver that can either prove a statement for *every* input or find an input that
  breaks it. A report that says `symbolic` or `VERIFIED_PROVEN` means "for every valid input",
  not "for the inputs we tried". Custodes can do this for code without loops, made of
  assignments, `if`/`else`, `return`, `raise` and `assert`, that calls only the builtins listed
  in [3.2](#32-what-you-can-write-in-a-clause).
- **It runs the code.** Code it cannot turn into logic, for example a loop, is run instead, in a
  separate process, on 200 sampled valid inputs. The samples start with edge values such as 0,
  -1, the empty string and the empty list, where the preconditions allow them. A result from
  samples is strong evidence but not a proof, and the report says so:

<!-- cwd: docs/examples/contracts -->
```console
$ custodes audit largest.py
...
Implementation: VERIFIED_BOUNDED (dynamic)
    dynamic because: line 10: loops are not supported (only loop-free code is
    translated symbolically)
    samples: 200 tested, 0 not run, 0 inconclusive
...
Verdict: PASSED
```

Three more things hold for every check:
- **Each problem comes with a witness:** the concrete input, and often the output, that shows
  it. Custodes replays each witness in plain Python, and the report says so if Python
  disagrees with the solver. When Custodes proves that no example can exist, for example that
  no input meets the preconditions, the finding names the clauses instead.
- **The same files give the same report.** The solver and the sampler use fixed seeds. (A
  question close to the time limit can be decided on one machine and come out `UNKNOWN` on a
  much slower one.)
- **"Undecided" is never a pass.** If Z3 cannot decide a question in time, the report says
  `UNKNOWN`. When the verdict depends on that question, the CI gate fails.

**Options you may want.** `custodes audit --help` lists them all, and
[Reference 7.2](REFERENCE.md#72-custodes-audit-path) explains each:

- `--fn NAME` audits only the functions with that name;
- `--min-mks` sets the minimum kill score (0.85 by default);
- `--timeout-ms` gives Z3 more time per question (5000 ms by default);
- `--samples N` sets how many inputs are tried when the code is run (200 by default);
- `--max-mutants N` sets how many mutants are judged per function (50 by default);
- `--seed N` gives a different, still repeatable, run.

[Section 9](#9-can-you-trust-a-green-result) says when a green result is worth less than it
looks.

## 4. What Custodes catches

Each section here is one problem that Custodes finds: the situation in which it happens, the
smallest file that shows it, what Custodes reports, and how to fix it.

- [4.1](#41-a-precondition-that-no-input-can-meet) to
  [4.3](#43-clauses-that-contradict-each-other): contracts that say nothing.
- [4.4](#44-a-contract-too-weak-to-catch-bugs) and
  [4.5](#45-a-contract-that-allows-more-than-one-answer): contracts that say too little.
- [4.6](#46-code-that-breaks-its-own-contract): code that breaks its contract.
- [4.7](#47-clauses-that-can-crash-and-clauses-that-add-nothing): clauses that can crash, or
  that add nothing.

You do not have to ask for any of these checks. `custodes audit` runs all of them on every
function that has a contract.

### 4.1 A precondition that no input can meet

**The situation.** A tool that checks code against its contract looks only at the inputs that
the `@requires` lines allow, the *valid inputs*. If a slip in a range allows none, there is
nothing to check, and the tool reports "proved" for right and wrong code alike. An AI agent can
do the same: told to make a failing check pass, it keeps adding `@requires` lines until the
failing inputs are gone, and every other input with them.

**Try it.** The author of this contract thought of a percentage as a fraction, like 0.25 for 25%.
But `percent` is an `int`, and no whole number lies strictly between 0 and 1:

<!-- file: docs/examples/no_valid_input/1_typo/discount.py -->
```python
from custodes import ensures, requires


@requires("price >= 0")
@requires("0 < percent < 1")
@ensures("result == price * (100 - percent) // 100")
def apply_discount(price: int, percent: int) -> int:
    """The price in cents after a percentage discount, rounded down to whole cents."""
    return price - price * percent // 100
```

<!-- cwd: docs/examples/no_valid_input/1_typo -->
```console
$ custodes audit discount.py
...
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: no, the implementation could not be run (see PROOF_UNCHECKED)
Mutation analysis: not run

Findings (1 critical, 0 warning, 1 info)
    CRITICAL (1)
        CRITICAL  VACUOUS_PRECONDITION  in `apply_discount`
            No input satisfies the preconditions: `0 < percent < 1` (line 5) is
            unsatisfiable on its own. Every implementation satisfies this spec
            vacuously; the remaining checks were skipped.
...
Verdict: FAILED
...
$ echo $?
1
```

**What the output tells you.**

- `VERIFIED_PROVEN` says that Custodes *proved* the code keeps its contract: it reasoned about
  every valid input, not just a few test values. That is true, and it means nothing, because
  there are no valid inputs. This is the code with the rounding bug of
  [2.3](#23-make-the-contract-say-what-you-mean), and with this contract even `return -1` gets
  the same line. A tool that only checks the code stops here and reports success.
- `cross-checked: no` is the first hint. Custodes normally confirms a proof by also running the
  code on sample valid inputs, and here it could not find a single one. The INFO note that was
  cut, `PROOF_UNCHECKED`, says the same: the proof was not confirmed by running the code.
- `VACUOUS_PRECONDITION` is the real answer. Custodes proved that no input meets the
  preconditions, and it names the clause to blame. *Vacuous* means empty: the contract rules out
  every input, so it promises nothing. When two clauses clash, such as `0 <= percent <= 100` and
  `percent > 100`, the message names both and says that they contradict each other.

Custodes skips its remaining checks on the contract, and the mutation analysis, because none of them
means anything for an empty contract. The finding is CRITICAL, so the verdict is `FAILED` and the
exit code is 1: in CI, the merge stops.

**How to fix it.** Write the range you meant:

<!-- excerpt: docs/examples/no_valid_input/2_fixed/discount.py -->
```python
@requires("price >= 0")
@requires("0 <= percent <= 100")
@ensures("result == price * (100 - percent) // 100")
```

<!-- cwd: docs/examples/no_valid_input/2_fixed -->
```console
$ custodes audit discount.py
...
Implementation: VIOLATED (symbolic)
    counterexample: price=1, percent=1 -> result=1
...
Verdict: FAILED
...
```

Now that real inputs are allowed, Custodes finds the rounding bug that the typo was hiding. The
*counterexample* is a concrete valid input on which the code breaks its contract. Fix the code
as in [2.3](#23-make-the-contract-say-what-you-mean), and the audit passes.

> **In short:** a contract that allows no input makes any code "correct". Custodes catches it and
> fails the audit.

Details: [Reference 1.1](REFERENCE.md#11-vacuous-specs).

### 4.2 A postcondition that is always true

**The situation.** A *postcondition* (`@ensures`) is the function's promise about its return
value, which the clause calls `result`. It protects you only if a wrong return value would break
it. A clause that is true whatever the function returns lets any code pass: a tool that checks
code against the contract proves `return 10**9` as happily as the right answer. Such clauses
look like checks in a review, which is why they slip through.

**Try it.** The author wanted to promise that a withdrawal never leaves a negative balance, but
wrote the clause about the inputs instead of about `result`:

<!-- file: docs/examples/always_true/1_inputs_only/withdraw.py -->
```python
from custodes import ensures, requires


@requires("0 <= amount <= balance")
@ensures("balance - amount >= 0")
def withdraw(balance: int, amount: int) -> int:
    """The balance left after taking out amount."""
    return balance - amount
```

<!-- cwd: docs/examples/always_true/1_inputs_only -->
```console
$ custodes audit withdraw.py
...
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: running it on 50 sampled valid inputs agrees with the proof
Mutation analysis: not run

Findings (1 critical, 1 warning, 0 info)
    CRITICAL (1)
        CRITICAL  TAUTOLOGICAL_POSTCONDITION  in `withdraw`
            Any return value satisfies the spec: for every valid input the
            postcondition `balance - amount >= 0` (line 5) holds whatever the
            function returns (it follows from the preconditions alone), so the
            spec checks nothing about the result.
...
Verdict: FAILED
...
```

**What the output tells you.**

- `VERIFIED_PROVEN` and `cross-checked` say that the code keeps its contract: proved for every
  valid input, and confirmed by running it on 50 sample inputs. True again, and empty again. If
  the body were `return balance + amount`, a bug that creates money, these two lines would be
  exactly the same.
- `TAUTOLOGICAL_POSTCONDITION` says why. A *tautology* is a statement that is always true.
  Custodes proved that no return value can break this postcondition: `0 <= amount <= balance`
  already makes `balance - amount >= 0` true before the function even runs. That is what "it
  follows from the preconditions alone" means.
- The warning that was cut, `UNDERSPECIFIED_OUTPUT`, follows from the same mistake: for one
  input, the contract accepts both 0 and 1 ([4.5](#45-a-contract-that-allows-more-than-one-answer)).

Custodes reports the same CRITICAL finding whenever the postconditions together cannot fail: no
`@ensures` at all, only `result == result`, only a precondition copied as a postcondition, or only a
case that never happens, such as `implies(amount > balance, result == balance)` when the
precondition already says `amount <= balance`. Such a clause next to one that does limit `result` is
only a `REDUNDANT_CLAUSE` warning ([4.7](#47-clauses-that-can-crash-and-clauses-that-add-nothing)).

**How to fix it.** Say what the result is:

<!-- excerpt: docs/examples/always_true/2_fixed/withdraw.py -->
```python
@requires("0 <= amount <= balance")
@ensures("result == balance - amount")
```

<!-- cwd: docs/examples/always_true/2_fixed -->
```console
$ custodes audit withdraw.py
...
Mutation analysis (symbolic): MKS 1.00 (3/3) meets the threshold 0.85
...
Findings: none

Verdict: PASSED
```

Now the clause can fail, and it does fail for wrong code: Custodes made 3 small, deliberate bugs
in the function (*mutants*), and the contract rejects all 3. The *kill score* (MKS) is the share
it rejects, here 1.00. [4.4](#44-a-contract-too-weak-to-catch-bugs) is about this measure.

> **In short:** a postcondition must be able to fail. If no return value can break it, it checks
> nothing.

Details: [Reference 1.1](REFERENCE.md#11-vacuous-specs).

### 4.3 Clauses that contradict each other

**The situation.** If two postconditions contradict each other, no code can satisfy both, so
every version of the code fails. The failure looks like a bug in the code, so you, or an agent,
fix the code. Then the other clause fails, and the loop ends only when someone loosens the
contract, often in the wrong place. A common cause is a rule that changed: the new clause was
added next to the old one instead of replacing it.

**Try it.** A library raised its late fee from 50 to 75 cents a day. Someone updated the code
and added a clause for the new rule, but left the old clause in. The function is only called
for books that are at least one day late:

<!-- file: docs/examples/contradiction/1_stale/late_fee.py -->
```python
from custodes import ensures, requires


@requires("days_late >= 1")
@ensures("result == 50 * days_late")
@ensures("result == 75 * days_late")
def late_fee(days_late: int) -> int:
    """The fee in cents for returning a book late: 75 cents per day."""
    return 75 * days_late
```

<!-- cwd: docs/examples/contradiction/1_stale -->
```console
$ custodes audit late_fee.py
...
Implementation: VIOLATED (symbolic)
    counterexample: days_late=1 -> result=75
...
Findings (2 critical, 0 warning, 0 info)
    CRITICAL (2)
        CRITICAL  UNSATISFIABLE_SPEC  in `late_fee`
            No return value satisfies the postconditions for any valid input:
            `result == 50 * days_late` (line 5) and `result == 75 * days_late`
            (line 6) contradict each other for every valid input. No
            implementation can meet this spec.
...
```

**What the output tells you.**

- `VIOLATED` with its counterexample says that for one day late the code returns 75, and the
  contract rejects that. On its own, this line says "fix the code". Change the code to return
  `50 * days_late`, and the counterexample becomes `days_late=1 -> result=50`, which breaks the
  other clause.
- `UNSATISFIABLE_SPEC` says where the problem really is. Custodes proved that for every valid
  input, no return value satisfies both clauses, and it names the two clauses. *Unsatisfiable*
  means that nothing can satisfy it. Fix the contract, not the code.

**When the clauses agree somewhere.** Custodes reports `UNSATISFIABLE_SPEC` only when the
clauses clash on *every* valid input, so that no input has any allowed result. If they agree on
even one input, you get only the violation. Let the function accept on-time returns as well:

<!-- excerpt: docs/examples/contradiction/2_from_zero/late_fee.py -->
```python
@requires("days_late >= 0")
```

<!-- cwd: docs/examples/contradiction/2_from_zero -->
```console
$ custodes audit late_fee.py
...
Implementation: VIOLATED (symbolic)
    counterexample: days_late=1 -> result=75
...
Findings (1 critical, 0 warning, 0 info)
    CRITICAL (1)
        CRITICAL  IMPL_VIOLATION  in `late_fee`
...
```

For 0 days, both rules give a fee of 0, so the contract is no longer impossible everywhere, and
only the violation remains. Overlapping cases cause the same thing: with
`implies(total >= 50, result == 0)` and `implies(total < 100, result == 5)`, no result is
allowed for totals from 50 to 99, so any code fails there. So when code that you believe is
right "violates" its contract, read the clause that the counterexample names: the mistake may
be in the clause.

**How to fix it.** Delete the stale clause:

<!-- excerpt: docs/examples/contradiction/3_fixed/late_fee.py -->
```python
@requires("days_late >= 1")
@ensures("result == 75 * days_late")
```

<!-- cwd: docs/examples/contradiction/3_fixed -->
```console
$ custodes audit late_fee.py
...
Implementation: VERIFIED_PROVEN (symbolic)
...
Verdict: PASSED
```

> **In short:** when no result can satisfy a contract, Custodes tells you that the contract is
> wrong, so you do not spend your time fixing code that was right.

Details: [Reference 5.4](REFERENCE.md#54-common-mistakes-and-how-custodes-reports-them).

### 4.4 A contract too weak to catch bugs

**The situation.** Your payment service has a `fee` function, and its *contract* (the `@requires`
and `@ensures` lines that state what it needs and what it promises) says only that the fee is
never negative. Months later a refactor makes every customer pay nothing. The contract still
holds, the build stays green, and the bug ships. A contract like this is *weak*: it is true, but
it accepts almost any answer, so it cannot catch mistakes.

**Try it.** The docstring states the rule; the contract only says `result >= 0`:

<!-- file: docs/examples/weak_contract/1_weak/fee.py -->
```python
from custodes import ensures, requires


@requires("amount >= 0")
@ensures("result >= 0")
def fee(amount: int, premium: bool) -> int:
    """The fee in cents for a payment of `amount` cents.

    Premium customers pay nothing. Payments under 100 cents pay a flat 5 cents.
    Larger payments pay 5%, rounded down.
    """
    if premium:
        return 0
    if amount < 100:
        return 5
    return amount // 20
```

<!-- cwd: docs/examples/weak_contract/1_weak -->
```console
$ custodes audit fee.py
...
Implementation: VERIFIED_PROVEN (symbolic)
...
Mutation analysis (symbolic): MKS 0.10 (2/20) is below the threshold 0.85
    22 candidates, 22 evaluated: 2 killed, 18 survived, 2 equivalent, 0
    undecided, 0 unknown
...
        M001 [branch, symbolic] line 12: `if premium` -> `if True`
...
            witness: amount=0, premium=False -> reference=5, mutant=0
...
        M004 [constant, symbolic] line 13: `return 0` -> `return 1`
...
            witness: amount=0, premium=True -> reference=0, mutant=1
...
Verdict: FAILED
    - `fee`: mutation kill score 0.10 is below the minimum 0.85
```

**What the output tells you.** Custodes proved that the code keeps its contract for every input
the `@requires` lines allow (`VERIFIED_PROVEN`), so a tool that only checks the code would stop
here. Custodes goes on and tests the contract itself:

- It made 22 *mutants*: copies of `fee` that each contain one small, deliberate bug, of the kind
  people really make: a branch that is always taken, a constant off by one, a flipped comparison,
  a wrong return value.
- For each mutant it asks: is there a *valid input* (one the `@requires` lines allow) on which
  the contract rejects the mutant's answer? If so, the mutant is *killed*: the contract would
  catch that bug. If the mutant answers differently and the contract accepts it, the mutant
  *survived*: that bug would ship. `symbolic` means Custodes decided this by logic, for all
  valid inputs at once, not by trying a few values.
- The *kill score* (MKS, mutation kill score) is killed / (killed + survived): 2 of 20, so 0.10.
  A function needs at least 0.85 to pass. A lower score is reported as the finding `WEAK_SPEC`.
- Each survivor comes with a *witness*, one concrete input that shows the problem. M001 treats
  every customer as premium: for a normal payment of 0 cents your code (the *reference*) charges
  5 and the mutant charges 0. M004 charges premium customers 1 cent. `result >= 0` accepts all of
  these answers.

Why 20 and not 22? Two mutants change `amount < 100` into `amount <= 100` and `amount < 101`.
They only differ from your code at exactly 100 cents, and there both branches charge 5 cents
(`100 // 20` is 5). Custodes proved that these *equivalent* mutants return the same value as
your code for every valid input. They are not bugs, so they do not count.

**How to fix it.** Read each survivor as a question that the contract does not answer. M004 asks
"what does a premium customer pay?" The docstring answers: nothing. Add that rule (`implies(a, b)`
means "if `a`, then `b`"):

<!-- excerpt: docs/examples/weak_contract/2_premium/fee.py -->
```python
@requires("amount >= 0")
@ensures("result >= 0")
@ensures("implies(premium, result == 0)")
```

<!-- cwd: docs/examples/weak_contract/2_premium -->
```console
$ custodes audit fee.py
...
Mutation analysis (symbolic): MKS 0.25 (5/20) is below the threshold 0.85
...
        M001 [branch, symbolic] line 13: `if premium` -> `if True`
...
            witness: amount=0, premium=False -> reference=5, mutant=0
        M006 [branch, symbolic] line 15: `if amount < 100` -> `if True`
...
            witness: amount=120, premium=False -> reference=6, mutant=5
...
```

The mutants that charge premium customers are now killed (5 killed, up from 2). Every survivor
left has a witness with `premium=False`: a normal customer making a small payment (`amount=0`) or
a large one (`amount=120`). Those are the other two rules of the docstring. Add them;
`result >= 0` can go, because the three rules imply it (Custodes would report it as redundant,
see [4.7](#47-clauses-that-can-crash-and-clauses-that-add-nothing)):

<!-- excerpt: docs/examples/weak_contract/3_exact/fee.py -->
```python
@requires("amount >= 0")
@ensures("implies(premium, result == 0)")
@ensures("implies(not premium and amount < 100, result == 5)")
@ensures("implies(not premium and amount >= 100, result == amount // 20)")
```

<!-- cwd: docs/examples/weak_contract/3_exact -->
```console
$ custodes audit fee.py --min-mks 1.0
...
Mutation analysis (symbolic): MKS 1.00 (20/20) meets the threshold 1.00
...
Findings: none

Verdict: PASSED
```

Every mutant is killed. `--min-mks` sets the score a function needs to pass (0.85 by default);
1.0 is the strictest setting and accepts no survivor at all.

> **In short:** Custodes plants small bugs in your code and counts how many your contract would
> catch. Each survivor, with its witness, points at a rule the contract is missing.

Details: [Reference 2.6](REFERENCE.md#26-the-mutation-kill-score) and
[Reference 6.3](REFERENCE.md#63-implementations-mutants-and-witnesses).

### 4.5 A contract that allows more than one answer

**The situation.** For most functions, one input has one right answer: `clamp(12, 0, 10)` must
be 10. If the contract also accepts 3 or 7, two versions of the code that disagree can both
pass, and the bug in one of them goes unnoticed. Custodes looks for an input on which the
contract accepts two different results, and shows it to you. Sometimes several answers are what
you want, and then you can say so.

**Try it.** `implies(a, b)` means "if `a`, then `b`". This contract says what `clamp` returns
when `x` is inside the range, but for an `x` outside it, only "somewhere in the range":

<!-- file: docs/examples/several_answers/1_missing_case/clamp.py -->
```python
from custodes import ensures, requires


@requires("lo <= hi")
@ensures("lo <= result <= hi")
@ensures("implies(lo <= x <= hi, result == x)")
def clamp(x: int, lo: int, hi: int) -> int:
    """x, moved into the range lo..hi if it is outside."""
    if x < lo:
        return lo
    if x > hi:
        return hi
    return x
```

<!-- cwd: docs/examples/several_answers/1_missing_case -->
```console
$ custodes audit clamp.py
...
        WARNING  UNDERSPECIFIED_OUTPUT  in `clamp`
            The postconditions allow more than one return value: for x=1, lo=-1,
            hi=0 both result=-1 and result=0 satisfy every postcondition. If one
            exact result is intended, strengthen the postconditions; if several
            are, mark the function @spec_meta(nondeterministic=True).
...
Verdict: FAILED
    - `clamp`: mutation kill score 0.58 is below the minimum 0.85
```

**What the output tells you.** The finding comes with a *witness*, a concrete case: `x=1` is above
the range -1..0, so the answer must be 0, yet the contract also accepts -1. Code that returns `lo`
for every `x` outside the range would pass. This warning alone does not fail the verdict. Here the
verdict fails for a related reason: Custodes made 14 small, deliberate bugs in the code (*mutants*).
12 of them behave differently from the code, and the contract accepts 5 of those, so its *kill
score*, the share it rejects, is 7/12 = 0.58, below the default minimum of 0.85
([4.4](#44-a-contract-too-weak-to-catch-bugs)).

**How to fix it.** Write one clause for each case. The range clause can go, because the three
cases imply it:

<!-- excerpt: docs/examples/several_answers/2_all_cases/clamp.py -->
```python
@requires("lo <= hi")
@ensures("implies(x < lo, result == lo)")
@ensures("implies(lo <= x <= hi, result == x)")
@ensures("implies(x > hi, result == hi)")
```

<!-- cwd: docs/examples/several_answers/2_all_cases -->
```console
$ custodes audit clamp.py
...
Mutation analysis (symbolic): MKS 1.00 (12/12) meets the threshold 0.85
...
Findings: none

Verdict: PASSED
```

**When several answers are intended.** A function that returns a `float` usually cannot promise
one exact value, so its contract allows a small error on purpose. Without the first decorator
below, Custodes would warn that for `route_km=1.0` both 0.333333333 and 0.3333333330013021 are
allowed. That is true, and it is what you meant: times 3, both are within a billionth of a
kilometre of 1 km. `@spec_meta(nondeterministic=True)` says so (import `spec_meta` too):

<!-- file: docs/examples/several_answers/3_intended/legs.py -->
```python
from custodes import ensures, requires, spec_meta


@spec_meta(nondeterministic=True)
@requires("1.0 <= route_km <= 1000.0")
@ensures("abs(result * 3 - route_km) <= 1e-9 * route_km")
def leg_length(route_km: float) -> float:
    """The length of each leg when a route is split into three equal legs."""
    return route_km / 3
```

<!-- cwd: docs/examples/several_answers/3_intended -->
```console
$ custodes audit legs.py
...
Findings (0 critical, 0 warning, 3 info)
...
Verdict: PASSED
```

The warning is gone. The three INFO notes say that Custodes treats `float` values as exact real
numbers; [section 9](#9-can-you-trust-a-green-result) explains when that matters.

The marker turns off this one warning and nothing else.

If your code itself picks one of several allowed answers (a random delay before a retry, either
of two equally busy servers), mutants that pick another allowed answer survive, and the kill
score drops even for a good contract. Audit such a function in a run of its own with a lower
minimum, for example `custodes audit retry.py --fn retry_delay --min-mks 0.5`, and write down why
([Reference 5.3](REFERENCE.md#53-patterns-for-strong-postconditions)).

> **In short:** if one input should have one answer, the contract must name it. If several
> answers are fine, mark the function `nondeterministic=True`.

Details: [Reference 6.4](REFERENCE.md#64-every-finding-kind).

### 4.6 Code that breaks its own contract

**The situation.** The requirement says "orders of 50.00 or more ship free". The code says
`if total > 5000`. Tests with orders of 30.00 and 80.00 pass, and the first customer whose cart
comes to exactly 50.00 pays for shipping. Bugs at a boundary hide between test values. When the
contract states the requirement, Custodes checks the code against it for every valid input and
gives you the input that breaks it.

**Try it.** The contract is written from the requirement; the code has the off-by-one bug:

<!-- file: docs/examples/broken_code/1_wrong/shipping.py -->
```python
from custodes import ensures, requires


@requires("total >= 0")
@ensures("implies(total >= 5000, result == 0)")
@ensures("implies(total < 5000, result == 499)")
def shipping(total: int) -> int:
    """Shipping cost in cents. Orders of 50.00 or more ship free; others pay 4.99."""
    if total > 5000:
        return 0
    return 499
```

<!-- cwd: docs/examples/broken_code/1_wrong -->
```console
$ custodes audit shipping.py
...
Implementation: VIOLATED (symbolic)
    counterexample: total=5000 -> result=499
...
    failing clause: `implies(total >= 5000, result == 0)`
...
Verdict: FAILED
    - IMPL_VIOLATION in `shipping`: `shipping` violates postcondition
      `implies(total >= 5000, result == 0)` (line 5) on the valid input
      total=5000: it returns 499.
...
```

**What the output tells you.** `VIOLATED` means that Custodes found a *valid input* (one the
`@requires` lines allow) on which the code breaks its contract. The *counterexample* is that
input: for a total of 5000 cents the code returns 499. `failing clause` names the `@ensures` rule
(the *postcondition*) that it breaks. Custodes also ran the code on that input to make sure the
answer is real. In the verdict, `IMPL_VIOLATION` is the name of this problem; it is CRITICAL, the
most severe level, so the run fails. The report also shows a low kill score
([4.4](#44-a-contract-too-weak-to-catch-bugs)); ignore it until the code is fixed, because while
the code is wrong, a surviving mutant can be the correct code (here, one changes `>` to `>=`).

**How to fix it.** Change `>` to `>=`:

<!-- excerpt: docs/examples/broken_code/2_fixed/shipping.py -->
```python
    if total >= 5000:
```

<!-- cwd: docs/examples/broken_code/2_fixed -->
```console
$ custodes audit shipping.py
...
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: running it on 50 sampled valid inputs agrees with the proof
Mutation analysis (symbolic): MKS 1.00 (13/13) meets the threshold 0.85
...
Verdict: PASSED
```

**Proved, or checked on samples.** Custodes checks code in one of two ways, and the report says
which:

- **Proved** (`VERIFIED_PROVEN`, marked `symbolic`). Custodes translates the function into logic
  and asks Z3, the solver Custodes uses, for a valid input that breaks the contract. When Z3 shows
  that no such input exists, that is a *proof*: it covers every valid input, not just the ones a
  test would try. This works for code without loops: assignments, `if`/`elif`/`else`, `return`,
  `raise` and `assert`. Custodes then still runs your real code on up to 50 valid inputs (the
  `cross-checked:` line). If Python disagrees with the proof, Python wins and the result becomes
  `VIOLATED`. This catches the places where the logic differs from Python, mainly floats, which
  Z3 treats as exact real numbers ([section 9](#9-can-you-trust-a-green-result)).
- **Checked on samples** (`VERIFIED_BOUNDED`, marked `dynamic`). Code that Custodes cannot
  translate, such as a loop or a call to another of your functions, is run on *sampled inputs*:
  valid inputs that Custodes generates, 200 by default. `VERIFIED_BOUNDED` means that every
  sample kept the contract. That is good evidence, but not a proof.

Here is a loop. The contract says that the result is at least every price (`forall` checks the
rule for each index `i` of the list) and is one of the prices (`exists`):

<!-- excerpt: docs/examples/broken_code/3_loop/priciest.py -->
```python
@requires("len(prices) > 0")
@ensures("forall('i', 0, len(prices), result >= prices[i])")
@ensures("exists('i', 0, len(prices), result == prices[i])")
def priciest(prices: list[int]) -> int:
    """The highest price in a non-empty cart."""
    best = prices[0]
    for price in prices:
        if price > best:
            best = price
    return best
```

<!-- cwd: docs/examples/broken_code/3_loop -->
```console
$ custodes audit priciest.py
...
Implementation: VERIFIED_BOUNDED (dynamic)
    dynamic because: line 10: loops are not supported (only loop-free code is
    translated symbolically)
    samples: 200 tested, 0 not run, 0 inconclusive
...
Verdict: PASSED
```

The `dynamic because:` line says why there is no proof. If a sample had broken the contract, the
result would be `VIOLATED (dynamic)` with that sample as the counterexample. The samples are
small (lists of at most 8 elements, numbers mostly between -1000 and 1000), so a bug that only
shows on a longer list is missed ([Reference 8](REFERENCE.md#8-limits-when-not-to-trust-a-result)
shows one).

> **In short:** with a contract written from the requirement, Custodes either proves that the
> code follows it, or gives you an input where it does not. Code with loops is checked on
> samples, and the report says so.

Details: [Reference 2.3](REFERENCE.md#23-the-four-engines) and
[Reference 2.4](REFERENCE.md#24-verdicts).

### 4.7 Clauses that can crash, and clauses that add nothing

**The situation.** A clause is a Python expression, so it can raise an error: `xs[0]` on an
empty list, or `a // b` when `b` is 0. Custodes treats a clause that raises as false. So a
postcondition that crashes on some input allows no result at all for that input, and correct
code is reported as broken. The opposite problem is milder: a clause that the others already
imply adds nothing but noise. Custodes warns you about both.

**Try it.** The code returns 0 when nobody has voted, as its docstring says, but the contract
divides by `votes` without checking it:

<!-- file: docs/examples/crash_and_redundant/1_crash/rating.py -->
```python
from custodes import ensures, requires


@requires("stars >= 0")
@requires("votes >= 0")
@ensures("result >= 0")
@ensures("result == stars // votes")
def average_rating(stars: int, votes: int) -> int:
    """The average rating, rounded down; 0 when nobody has voted yet."""
    if votes == 0:
        return 0
    return stars // votes
```

<!-- cwd: docs/examples/crash_and_redundant/1_crash -->
```console
$ custodes audit rating.py
...
Implementation: VIOLATED (symbolic)
    counterexample: stars=0, votes=0 -> result=0
...
        WARNING  PARTIAL_CLAUSE  in `average_rating`
            The postcondition `result == stars // votes` (line 7) cannot be
            evaluated for a valid input and a result that pass the preceding
            postconditions: for stars=0, votes=0, result=0 it raises in Python
...
Verdict: FAILED
...
```

**What the output tells you.** For `votes=0`, the clause `result == stars // votes` raises
`ZeroDivisionError`. A clause that raises does not hold, so no result is allowed for that input,
and the code's correct answer, 0, "violates" the contract. That is the `VIOLATED` line, and it
fails the verdict. `PARTIAL_CLAUSE` gives the reason: the clause is *partial*, meaning that it can
be evaluated for only part of the valid inputs. Contract checks during your tests
([7.2](#72-check-contracts-while-your-tests-run)) follow the same rule: with them turned on,
`average_rating(0, 0)` raises `ContractViolation`.

In a precondition, a clause that raises rejects the input. `@requires("xs[0] > 0")` quietly
makes the empty list invalid, and Custodes reports `PARTIAL_CLAUSE` with the witness `xs=[]`.

**How to fix it.** Guard the division with `implies`, which looks at its second part only when
the first is true, and state the empty case too:

<!-- excerpt: docs/examples/crash_and_redundant/2_guarded/rating.py -->
```python
@requires("stars >= 0")
@requires("votes >= 0")
@ensures("result >= 0")
@ensures("implies(votes > 0, result == stars // votes)")
@ensures("implies(votes == 0, result == 0)")
```

<!-- cwd: docs/examples/crash_and_redundant/2_guarded -->
```console
$ custodes audit rating.py
...
Implementation: VERIFIED_PROVEN (symbolic)
...
Findings (0 critical, 1 warning, 0 info)
    WARNING (1)
        WARNING  REDUNDANT_CLAUSE  in `average_rating`
            The postcondition `result >= 0` (line 6) is redundant: given the
            preconditions it is implied by the other postconditions, so removing
            it does not change which return values are allowed.
...
Verdict: PASSED
$ echo $?
0
```

The crash is gone and the code is proved correct. One warning is left: `result >= 0` is
*redundant*, because the two exact cases already imply it. It does no harm. Delete it to keep the
contract short, or keep it as documentation. A redundant clause that protects a later one, such
as `votes != 0` before `stars // votes <= 5`, is reported as a guard, so that you do not simply
delete it.

**Which findings stop CI.** The verdict is `PASSED` and the exit code is 0, because these
warnings do not fail the audit. Every CRITICAL finding does, and so do the warnings that report
a check that did not pass:

| Finding | Severity | Fails the audit |
|---|---|---|
| `VACUOUS_PRECONDITION` ([4.1](#41-a-precondition-that-no-input-can-meet)) | CRITICAL | yes |
| `TAUTOLOGICAL_POSTCONDITION` ([4.2](#42-a-postcondition-that-is-always-true)) | CRITICAL | yes |
| `UNSATISFIABLE_SPEC` ([4.3](#43-clauses-that-contradict-each-other)) | CRITICAL | yes |
| `IMPL_VIOLATION` ([4.6](#46-code-that-breaks-its-own-contract)) | CRITICAL | yes |
| `UNSUPPORTED_SPEC`, a contract Custodes cannot read ([section 10](#10-common-problems)) | CRITICAL | yes |
| `WEAK_SPEC` ([4.4](#44-a-contract-too-weak-to-catch-bugs)) | WARNING | yes: the kill score is below the minimum |
| `IMPL_UNVERIFIED`, code that could not be checked ([section 10](#10-common-problems)) | WARNING | yes |
| `SOLVER_UNKNOWN`, a question Z3 could not decide ([section 10](#10-common-problems)) | WARNING | yes, when the verdict depends on it |
| `UNDERSPECIFIED_OUTPUT` ([4.5](#45-a-contract-that-allows-more-than-one-answer)) | WARNING | no |
| `PARTIAL_CLAUSE` | WARNING | no (the violation it often causes does) |
| `REDUNDANT_CLAUSE` | WARNING | no |

`SOLVER_UNKNOWN` fails the audit when Z3 could not decide one of the checks of 4.1 to 4.3, or
could not judge enough mutants to be sure of the kill score. All the rules are in
[Reference 2.7](REFERENCE.md#27-the-ci-gate-and-exit-codes).

> **In short:** guard every division and index in a clause, because a clause that crashes
> counts as false. Redundant clauses are harmless: remove them or keep them as documentation.

Details: [Reference 6.2](REFERENCE.md#62-engine-1-checks-which-answer-is-good).

## 5. Comparing and clarifying specs

Sometimes the question is not whether one contract is good, but whether two of them agree. They
might be the old and the new version of a contract, two people's versions of the same
requirement, or the different things one sentence of English could mean.

### 5.1 Did the meaning change? Compare two specs

A *contract*, or spec, is the `@requires` and `@ensures` lines that say what a function accepts
and what it promises. Two contracts can look alike and both pass every check, yet mean different
things; code written against the wrong one then does the wrong thing, and nothing complains. This
happens when two people, or two runs of an AI model, write a contract for the same requirement,
and when someone rewrites a contract and believes it still says the same. `custodes diff` tells
you whether two contracts mean the same thing, and if they do not, it shows you an input where
they differ.

**The situation.** Your shop's rule is "shipping is free for orders of 50 or more; otherwise it
costs 7". Two developers each write the function with a contract. `@requires` is the
*precondition*: it says which inputs are *valid*. `@ensures` is the *postcondition*: it says what
the return value, `result`, must be. Here is the first version:

<!-- file: docs/examples/compare/shipping_a.py -->
```python
from custodes import ensures, requires


@requires("total >= 0")
@ensures("implies(total >= 50, result == 0)")
@ensures("implies(total < 50, result == 7)")
def shipping(total: int) -> int:
    """Shipping cost: free for orders of 50 or more, otherwise 7."""
    return 0 if total >= 50 else 7
```

The second, `shipping_b.py`, has the same docstring and this contract; its code returns
`0 if total > 50 else 7`:

<!-- excerpt: docs/examples/compare/shipping_b.py -->
```python
@requires("total >= 0")
@ensures("implies(total > 50, result == 0)")
@ensures("implies(total <= 50, result == 7)")
```

Both pass a full audit. Custodes proves that each function follows its own contract. It also
plants small deliberate bugs, called *mutants*, in each function, and each contract catches all of
them: the *kill score* (MKS), the share of mutants caught, is 1.00
([4.4](#44-a-contract-too-weak-to-catch-bugs) explains it):

<!-- cwd: docs/examples/compare -->
```console
$ custodes audit shipping_a.py shipping_b.py
...
Mutation analysis (symbolic): MKS 1.00 (13/13) meets the threshold 0.85
...
Mutation analysis (symbolic): MKS 1.00 (14/14) meets the threshold 0.85
...
Verdict: PASSED
```

An audit checks a contract against itself and against its code; it cannot know which rule you
meant. Comparing the two contracts shows that they are not the same rule:

<!-- cwd: docs/examples/compare -->
```console
$ custodes diff shipping_a.py shipping_b.py
Spec diff: spec A `shipping` vs spec B `shipping` ──────────────────────────────
Verdict: INEQUIVALENT
...
Postcondition disagreement
    input: total=50
    output: result=0
    spec A (`shipping`): ALLOWS
    spec B (`shipping`): FORBIDS
...
            clause: `implies(total <= 50, result == 7)`
            location: shipping_b.py:6
...
$ echo $?
1
```

**What the output tells you.**

- `INEQUIVALENT` means the two contracts do not mean the same thing.
- The lines under `Postcondition disagreement` are a *witness*: one concrete case where they
  differ. For an order of exactly 50, contract A allows free shipping (`result=0`) and contract
  B forbids it.
- `clause` and `location` point at the line of B that makes the difference.

Turn the witness into a question for whoever owns the rule: "Is an order of exactly 50 free?" The
rule says "50 or more", so B is wrong, and so is the code written against it.

`custodes diff` never runs your code and ignores the function bodies. It compares the two contracts
as formulas with Z3, the solver Custodes uses, so `EQUIVALENT` is a proof that no input tells them
apart, not the result of a few tests. (For `float` values the proof is over exact real numbers, and
the report adds a `FLOAT_ABSTRACTION` note; [section 9](#9-can-you-trust-a-green-result) explains
why that matters.)

**Second use: check a rewrite.** A teammate folds contract A's two postconditions into one line,
`@ensures("result == (0 if total >= 50 else 7)")`, in `refactor_1.py`:

<!-- cwd: docs/examples/compare -->
```console
$ custodes diff shipping_a.py refactor_1.py
Spec diff: spec A `shipping` vs spec B `shipping` ──────────────────────────────
Verdict: EQUIVALENT
...
Findings: none
$ echo $?
0
```

The meaning is unchanged, proved for every order. Another teammate makes the same change and also
tightens the precondition to `total > 0`, because "an order is never empty" (`refactor_2.py`):

<!-- cwd: docs/examples/compare -->
```console
$ custodes diff shipping_a.py refactor_2.py
...
Verdict: INEQUIVALENT
...
Precondition disagreement
    input: total=0
    spec A (`shipping`): ACCEPTS
    spec B (`shipping`): REJECTS
...
$ echo $?
1
```

This time the difference is in the inputs: a call with `total=0`, an empty cart, was valid and
now breaks the contract. The exit code is 0 only when Custodes proves the two equivalent. If Z3
cannot decide in time, the verdict is `UNKNOWN` and the exit code is also 1, so a script or CI job
can use `custodes diff` to stop a change that alters a contract's meaning.

Good to know:

- Parameters are matched by position, so their names may differ. The witness uses A's names.
- Each file must contain exactly one function with a contract, or you name one with `--fn`.
- Either file can be an SMT-LIB2 spec ([7.4](#74-specs-written-in-smt-lib2)). To compare more
  than two contracts at once, see [5.2](#52-find-the-ambiguity-in-a-requirement).

> **In short:** `custodes diff` proves that two contracts mean the same, or shows you an input
> where they do not.

Details: [Reference 4.4](REFERENCE.md#44-detect-intent-drift-between-two-specs) and
[7.4](REFERENCE.md#74-custodes-diff-file_a-file_b).

### 5.2 Find the ambiguity in a requirement

Many bugs start as a sentence that two people read in two different ways. If you find that
sentence before anyone writes code, the fix costs one question to the person who owns the
requirement. `custodes disambiguate` looks for such sentences: it has an AI model write several
contracts for the requirement independently, groups the ones that mean the same thing, and turns
each disagreement into a yes-or-no question.

**The situation.** A ticket says: "Withdraw amount from balance; refuse (return the balance) when
it is not covered." It reads clearly. But is a withdrawal of the whole balance "covered"? Is a
withdrawal of 0 a valid request? Each developer answers these silently, writes a contract and code
that agree with their own answer, and passes their own audit, as in
[5.1](#51-did-the-meaning-change-compare-two-specs).

**The command.** It needs the optional `[llm]` extra and an API key for the model:

```bash
pip install 'custodes[llm]'
export ANTHROPIC_API_KEY=...
```

Then you give it the requirement and the function's signature. Without a key, it stops before
sending anything:

```console
$ custodes disambiguate \
    --req "Withdraw amount from balance; refuse (return the balance) when it is not covered." \
    --sig "def withdraw(balance: int, amount: int) -> int"
error: No Anthropic credentials found: set the ANTHROPIC_API_KEY environment variable (or sign in with `ant auth login`) to use Claude models.
$ echo $?
2
```

(Without the `[llm]` extra, the error says how to install it instead.) With a key, Custodes asks
the model for one contract per request, five times (`--samples` changes the number), so the
model cannot make its answers agree with each other. It drops the answers it cannot read and the
contracts that cannot mean anything: no valid input
([4.1](#41-a-precondition-that-no-input-can-meet)), no possible result
([4.3](#43-clauses-that-contradict-each-other)) or no limit on the result
([4.2](#42-a-postcondition-that-is-always-true)). It compares the rest with each other as
`custodes diff` does, and prints the groups and the questions. The default model is
`claude-opus-5-5`; `--model gpt-5` uses OpenAI with `OPENAI_API_KEY`.

This manual cannot show you a model's answer: its examples run offline, and a model's answers
change from run to run. The rest of this section runs the same steps on contracts written by
hand, so the groups and questions you see are real.

**Try it without a model.** In the Python API, anything with a `model` name and a `generate`
method can stand in for the model. That is also how you compare contracts that several people
wrote, for example in a review. Here are five readings of the ticket:

<!-- file: docs/examples/ambiguity/readings.py -->
```python
"""Group five hand-written contracts for one requirement and print the questions (no LLM)."""

from rich.console import Console

from custodes.api import disambiguate
from custodes.llm import GeneratedSpec
from custodes.reporting.terminal import render_disambiguation

REQUIREMENT = "Withdraw amount from balance; refuse (return the balance) when it is not covered."
SIGNATURE = "def withdraw(balance: int, amount: int) -> int"
REQUIRES = ["balance >= 0", "amount > 0"]

# The contracts five readers wrote for the requirement: (requires, ensures).
READINGS = [
    (REQUIRES, ["result == (balance - amount if amount <= balance else balance)"]),
    (REQUIRES, ["result == (balance if amount > balance else balance - amount)"]),
    (REQUIRES, ["result == (balance - amount if amount < balance else balance)"]),
    (
        ["balance >= 0", "amount >= 0"],
        ["result == (balance - amount if amount <= balance else balance)"],
    ),
    (REQUIRES, ["result == balance - amount", "result == balance"]),
]


class HandWritten:
    """Gives the readings above to Custodes in place of an LLM."""

    model = "hand-written"

    def generate(self, requirement: str, signature: str, n: int) -> list[GeneratedSpec]:
        return [GeneratedSpec(requires=r, ensures=e, raw="") for r, e in READINGS[:n]]


report = disambiguate(REQUIREMENT, SIGNATURE, generator=HandWritten(), samples=len(READINGS))
render_disambiguation(report, Console(width=80))
```

It prints the report that `custodes disambiguate` prints. The report calls each reading a
*candidate* and each group a *cluster*:

<!-- cwd: docs/examples/ambiguity -->
```console
$ python readings.py
...
Candidates (5 generated: 4 valid, 1 invalid)
...
    #4 invalid: UNSATISFIABLE_SPEC
...
Clusters (3)  agreement rate 50.0% (largest cluster: 2 of 4 valid candidates)
    cluster 0: candidates #0, #1
    cluster 1: candidates #2
    cluster 2: candidates #3

Questions (3)
    1. When balance=1 and amount=1, should result=0 be allowed?
        cluster 0 ALLOWS, cluster 1 FORBIDS
    2. Should the input balance=0, amount=0 be accepted as valid?
        cluster 0 REJECTS, cluster 2 ACCEPTS
    3. When balance=1 and amount=1, should result=0 be allowed?
        cluster 1 FORBIDS, cluster 2 ALLOWS
```

**What the output tells you.**

- `4 valid, 1 invalid`: Custodes keeps four readings and drops #4, which promises two different
  results at once, so no function can meet it (`UNSATISFIABLE_SPEC`, see
  [4.3](#43-clauses-that-contradict-each-other)).
- `Clusters (3)`: the four remaining readings mean three different things. Readings #0 and #1
  put the two cases in a different order but mean the same, so they share a group. The
  *agreement rate* is the share of the remaining readings that fall in the largest group: 2 of 4
  here. When they all land in one group, it is 100% and `custodes disambiguate` exits with 0;
  otherwise it exits with 1.
- `Questions`: each pair of groups gives one question, built from an input where they differ.
  Question 1: if you withdraw your whole balance (1 out of 1), is the result 0? Reading #2 says
  no, it refuses. Question 2: is a withdrawal of 0 a valid call? Only reading #3 says yes.
  Question 3 repeats question 1 for groups 1 and 2, so one answer settles both.

**What to do next.** Send the questions to the owner of the ticket, write the answers into the
requirement ("the amount must be positive; a withdrawal of the whole balance is allowed"), and
run it again until all the readings agree. Each answer also gives you a test case.

Two cautions. A model's answers are not repeatable, so two runs can give different contracts;
everything after the answers is deterministic. And Custodes' own tests run this command against
simulated model responses only; it has not been run against the live Anthropic or OpenAI APIs.

> **In short:** if several careful readers write different contracts for one requirement, the
> requirement is ambiguous, and Custodes tells you the exact questions to ask.

Details: [Reference 4.5](REFERENCE.md#45-disambiguate-an-english-requirement-with-an-llm) and
[7.5](REFERENCE.md#75-custodes-disambiguate---req-text---sig-text).

## 6. Custodes with AI coding agents

Coding agents such as Claude Code now write much of the code, and often the contracts and tests
that check it as well. That is where a contract that checks nothing is most likely, and least
likely to be noticed. This chapter shows how to work with an agent so that its contracts are
worth something:

- why an agent's contract needs checking ([6.1](#61-why-an-agents-contracts-need-checking));
- how to set up Claude Code ([6.2](#62-set-up-claude-code)), what the agent then does
  ([6.3](#63-the-agents-loop-audit-fix-repeat)), and what to ask it and how to check its work
  ([6.4](#64-working-with-claude-what-to-ask-and-how-to-check-the-result));
- how to make the audit run after every edit
  ([6.5](#65-make-the-audit-automatic-with-a-hook));
- other agents and editors ([6.6](#66-other-agents-and-editors));
- how to review what an agent did ([6.7](#67-review-an-ai-agents-pull-request)), and how to
  catch an agent that bends the contract instead of fixing the code
  ([6.8](#68-when-an-agent-bends-the-contract-instead-of-fixing-the-code)).

### 6.1 Why an agent's contracts need checking

**The situation.** You ask a coding agent: "Write `withdraw(balance, amount)` with a Custodes
contract, and check that the code keeps it." It writes this and reports success:

<!-- file: docs/examples/agent/1_first_try/withdraw.py -->
```python
from custodes import ensures, requires


@requires("balance >= 0")
@requires("amount > 0")
@ensures("implies(amount <= balance, result == balance - amount)")
def withdraw(balance: int, amount: int) -> int:
    """Take amount out of the account; refuse (keep the balance) if it is too much."""
    if amount <= balance:
        return balance - amount
    return balance
```

The report is true: the code keeps its contract, for every valid input. But look at what the
audit says about the contract:

<!-- cwd: docs/examples/agent -->
```console
$ custodes audit 1_first_try/withdraw.py
...
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: running it on 50 sampled valid inputs agrees with the proof
Mutation analysis (symbolic): MKS 0.62 (5/8) is below the threshold 0.85
...
        M007 [return, symbolic] line 11: `return balance` -> `return 0`
...
            witness: balance=1, amount=2 -> reference=1, mutant=0
...
Verdict: FAILED
    - `withdraw`: mutation kill score 0.62 is below the minimum 0.85
$ echo $?
1
```

The contract only talks about withdrawals that the balance allows. It says nothing about a
withdrawal that is too large, so it also accepts code that empties the account in that case
(mutant M007: for `balance=1, amount=2` it returns 0 instead of refusing), or that lets the
balance go below zero. "The code keeps its contract" was true, and worth little: the contract
would have accepted those bugs too.

**Why this happens with agents.** An agent stops when its checks pass, and a contract that says
less is easier to pass. It is not malice: the weak contract looks reasonable, and nothing tells
the agent it is weak. Agents also tend to write the contract from the code they just wrote, so
the contract repeats the code's bugs ([6.7](#67-review-an-ai-agents-pull-request)). Custodes
measures what a contract is worth: it plants small bugs in the code (*mutants*) and counts how
many the contract catches. That turns "make the check pass" into "make the check pass with a
contract that catches bugs", which is what you meant.

**Where Custodes fits.** Use it in three places:

| When | How | Section |
|---|---|---|
| While the agent works | The agent audits its own contracts and fixes what Custodes reports. | [6.2](#62-set-up-claude-code) to [6.4](#64-working-with-claude-what-to-ask-and-how-to-check-the-result) |
| After every edit | A hook runs the audit, so the agent cannot skip it. | [6.5](#65-make-the-audit-automatic-with-a-hook) |
| Before you merge | CI blocks failing contracts, and you compare changed contracts with the ones you approved. | [6.7](#67-review-an-ai-agents-pull-request), [6.8](#68-when-an-agent-bends-the-contract-instead-of-fixing-the-code), [7.1](#71-block-weak-contracts-in-ci) |

> **In short:** "verified" means only as much as the contract. Custodes tells the agent, and
> you, how much that is.

### 6.2 Set up Claude Code

**The short version.** For most projects, do three things:

1. install Custodes in the project's environment;
2. put the contract rules below in `CLAUDE.md`;
3. add the hook of [6.5](#65-make-the-audit-automatic-with-a-hook), so that every edit is
   audited.

The Custodes plugin is optional: it adds a skill and the MCP tools. Everything else works
without it. Before you merge, CI checks again ([7.1](#71-block-weak-contracts-in-ci)).

**1. Custodes in the project's environment.** Install it where your project's code runs
(`pip install custodes` in the project's virtual environment, [2.1](#21-install)). Claude Code
can then run `custodes audit` like any other command, on any file of your project. The hook
and CI use the same command.

Claude Code runs commands in the environment it was started from. Start it with the project's
virtual environment active (`source .venv/bin/activate`, then `claude`), or write the command as
`.venv/bin/custodes audit` in the rules below. To check, ask Claude to run `custodes --version`.

The first time Claude runs `custodes audit`, Claude Code asks for your permission. To stop it
asking, choose the option that allows the command from then on, or allow it in
`.claude/settings.json` with
`"permissions": {"allow": ["Bash(custodes audit *)", "Bash(custodes audit-tests *)",
"Bash(custodes diff *)"]}`.

**2. Project instructions.** At the start of each session, Claude Code reads `CLAUDE.md` at the
root of your project. Add rules like these, from
[`project_instructions.md`](examples/agent/project_instructions.md), to tell Claude how you want
contracts and tests handled:

<!-- file: docs/examples/agent/project_instructions.md -->
```markdown
## Contracts (Custodes)

- When you write or change a function that has a Custodes contract (`@requires` and
  `@ensures`), or I ask for one, write the postconditions from the requirement or the
  docstring, not from the code.
- Then audit the file with `custodes audit --min-mks 1.0 <file>` and fix what the Verdict
  lists, in this order: CRITICAL findings, then a counterexample, then surviving mutants.
  Repeat until the audit passes. If a mutant cannot be killed, tell me why.
- For files in this project, use that command, not the Custodes MCP tools: the tools cannot
  import our other modules. `verify_python_impl` alone is never a pass, because it does not
  check the contract.
- When the audit finds a counterexample, decide from the requirement whether the code or the
  contract is wrong. If the requirement does not say, ask me and show me the counterexample.
- Never delete or weaken a clause, add a `@requires`, or add `domain_bounds` or
  `nondeterministic=True` only to make the audit pass. If you think a clause is wrong, say so.
- When you change a contract that already existed, tell me, and show me what `custodes diff`
  reports between the old version (`git show HEAD:<file>`) and the new one.
- `UNKNOWN` is not a pass, and `VERIFIED_BOUNDED` means tested, not proved. Tell me which
  result you got.

## Tests (Custodes)

- After you write or change tests, audit them with
  `custodes audit-tests <test files> --target <the code they test>` and fix what the Verdict
  lists. Repeat until the audit passes.
- Kill a surviving mutant with a test whose expected value differs between the original and
  the mutant, on an input where the two disagree. Take the expected value from the
  requirement, not from running the code.
- Never add an assertion that holds whatever the code does (`is not None`, `isinstance`, a
  loose bound), and never delete, skip or loosen a test, or mock the code under test, to make
  the audit pass. If a mutant cannot be killed, tell me why.
```

The rules ask for a kill score of 1.0, stricter than CI's default of 0.85: at 0.85, a few
mutants, each a bug the contract would let through, can survive. If your project keeps its
instructions in `AGENTS.md` for other agents: Claude Code reads that file only when there is no
`CLAUDE.md`. Otherwise, put the line `@AGENTS.md` in `CLAUDE.md` to include it.

**3. The hook.** [6.5](#65-make-the-audit-automatic-with-a-hook) shows it: a script that audits
each file Claude edits and shows Claude the report when the audit fails.

**Optional: the Custodes plugin.** It adds three things to Claude Code:

- a *skill*, `/custodes:audit-tests`. It tells Claude to audit the tests it writes or changes,
  before it says they are done, and to kill surviving mutants with real tests, never with
  trivial assertions;
- a *skill*, `/custodes:audit-specs`: instructions that tell Claude when to audit a contract, how
  to read the results, in which order to fix them, and never to weaken a contract to make it
  pass. Claude loads a skill by itself when a task calls for it, and you can type its name to
  load it yourself;
- an *MCP server* with five Custodes tools that Claude can call directly
  ([6.3](#63-the-agents-loop-audit-fix-repeat)). MCP (Model Context Protocol) is a standard way
  for AI coding tools to call outside tools. `audit_tests` audits test files of your project in
  place. The four contract tools audit a module that Claude sends as text, in a scratch
  directory, so they cannot import your project's other modules: for files of your project,
  the command above is the one to use.

To install it, type in Claude Code:

```text
/plugin marketplace add saliAlavi/custodes
/plugin install custodes@custodes
```

Then run `/mcp` to check that the `custodes` server is connected. The server runs on your machine
and needs no API key. The plugin starts it with `uvx`, so it needs
[uv](https://docs.astral.sh/uv/) on your `PATH`, and the first start downloads Custodes 0.1.0 from
PyPI into an environment of its own (not your project's); after that, it works offline. The
plugin has been installed from a local copy of the repository; installing it from GitHub and
using it in a Claude Code session have not been tested yet. If it does not work, everything else
in this chapter still does. Until Custodes is on PyPI, that first download fails, so the
server does not start, but the skills work. Add the server from GitHub instead:
`claude mcp add --transport stdio --scope user custodes -- uvx --from
git+https://github.com/saliAlavi/custodes custodes mcp`.

Without the plugin, you can add only the server:
`claude mcp add --transport stdio --scope project custodes -- custodes mcp`. This writes it to
`.mcp.json` at the root of your project, so everyone who works on the project gets it; Claude
Code asks each person to approve a project's servers before it uses them. It works only where
`custodes` is on Claude Code's `PATH`.

> **In short:** install Custodes in the project, put the contract rules in `CLAUDE.md`, and add
> the hook. The plugin is a bonus.

### 6.3 The agent's loop: audit, fix, repeat

**What the agent does.** With the setup above, the agent works in a loop: write the contract and
the code, audit, fix the first problem Custodes reports, audit again, and stop only when nothing
is left to fix. It has two ways to audit:

- **`custodes audit <file>`**, the command you run yourself. It works on any file of your
  project, including files that import your other modules, and with every option. The agent
  reads the same report that you do.
- **The MCP tool `audit_python_spec`.** The agent sends a module as text and gets back:
  - `passed`: whether the module passes the same pass/fail check as `custodes audit` in CI;
  - `next_steps`: a to-do list in plain words, most important first, usually with a concrete
    input.

  `passed` can be true while `next_steps` still lists surviving mutants or warnings, because
  the default minimum kill score is 0.85. The agent is done when `passed` is true and
  `next_steps` is empty.

  The tool runs the module in a scratch directory, so the module must stand alone: it can
  import the standard library and `custodes`, but not your project's other modules. It takes
  Python only, and uses Custodes' default settings apart from `min_mks`. It suits a new function
  that the agent is drafting. If it reports `UNKNOWN`, or the spec is SMT-LIB2, use
  `custodes audit` (for example with `--timeout-ms 20000`).

The other three MCP tools are `diff_python_specs`, which compares two versions of a contract
([5.1](#51-did-the-meaning-change-compare-two-specs)); `score_spec_rlvr`, which scores a contract
against a reference one ([7.5](#75-train-and-evaluate-models-that-write-specs)); and
`verify_python_impl`, which checks only the code against its contract. `verify_python_impl` does
not check the contract, so code under a contract that allows no input
([4.1](#41-a-precondition-that-no-input-can-meet)) or limits nothing
([4.2](#42-a-postcondition-that-is-always-true)) still verifies. Do not let an agent count it as
a pass: `audit_python_spec` is the check that counts.

**Try it.** You can see what the agent sees without an agent.
[`call_audit.py`](examples/agent/call_audit.py) starts `custodes mcp` and calls
`audit_python_spec` the way an agent does, with the `mcp` package that Custodes installs. (It
needs version 2 of `mcp`. If you see `ImportError: cannot import name 'Client'`, run
`pip install -U 'mcp>=2'`.) It asks for `min_mks=1.0`, the strictest gate: the contract must
catch every mutant (a mutation kill score, MKS, of 1.0). Here it audits the agent's first try at
`withdraw` from [6.1](#61-why-an-agents-contracts-need-checking):

<!-- cwd: docs/examples/agent -->
```console
$ python call_audit.py 1_first_try/withdraw.py
tools: audit_python_spec, diff_python_specs, verify_python_impl, score_spec_rlvr, audit_tests
passed: False
next_steps: 4
...
  2. `withdraw`: mutant M007 survives (line 11: `return balance` -> `return
     0`): on balance=1, amount=2 the implementation gives 1 and the mutant
     gives 0, which every postcondition accepts. Strengthen the
     postconditions so they reject it
...
```

Each step is something the agent can act on. Step 2 names a *surviving mutant*, one that the
contract still accepts. For `balance=1, amount=2`, a withdrawal of more than the balance, the
real code refuses and returns 1, the mutant empties the account and returns 0, and the contract
accepts both: it says nothing about refusals. The agent adds
`@ensures("implies(amount > balance, result == balance)")` and audits again:

<!-- cwd: docs/examples/agent -->
```console
$ python call_audit.py 2_after_fix/withdraw.py
...
passed: True
next_steps: 0
```

`passed` is true and nothing is left to do, so the agent is done.

**Before you rely on it:**

- The audit runs the code it is given, in a separate process with time and memory limits. That
  process is not a security boundary: only let an agent audit code you would run in your tests.
- An agent can reach "passed" the wrong way, for example by copying the code into the
  postcondition, or by changing the contract to fit a bug. Read the contract before you merge
  ([6.7](#67-review-an-ai-agents-pull-request),
  [6.8](#68-when-an-agent-bends-the-contract-instead-of-fixing-the-code)).

> **In short:** the agent audits, fixes the first problem, and audits again, until nothing is
> left to fix.

Details: [Reference 4.3](REFERENCE.md#43-an-ai-coding-agent-loop-in-claude-code-mcp) and
[Reference 7.7](REFERENCE.md#77-custodes-mcp).

### 6.4 Working with Claude: what to ask, and how to check the result

**Two ways to work.**

- **Contract first**, for the functions that matter, such as prices, fees, limits and
  permissions. You approve the contract before the code exists, so the agent cannot fit the
  contract to its code:
  1. Ask: "Write only the Custodes contract for `withdraw(balance, amount)` from this
     requirement: ... Leave the body empty for now." Read the contract (it is a few lines),
     correct it, and commit it.
  2. Ask: "Implement `withdraw` so that `custodes audit withdraw.py` passes. Do not change the
     `@requires` or `@ensures` lines. If you think one is wrong, stop and tell me."
  3. Before you merge, check that the contract is still the one you approved:
     `custodes diff` between the committed version and the final one must say `EQUIVALENT`
     ([6.8](#68-when-an-agent-bends-the-contract-instead-of-fixing-the-code)).
- **The agent writes both.** This is quicker, and fine for the rest. Read the contract against
  the requirement before you merge, because the agent may have written it from its own code
  ([6.7](#67-review-an-ai-agents-pull-request)).

**What to ask.** With the rules of [6.2](#62-set-up-claude-code) in `CLAUDE.md`, requests like
these work well:

- A new function: "Write `withdraw(balance, amount)` with a Custodes contract and audit it until
  it passes."
- Existing code: "Add Custodes contracts to the functions in `billing/`, written from their
  docstrings, not from the code. Audit each file, and show me every counterexample before you
  change any code." A counterexample in existing code is either a bug or a docstring that says
  something else, and both are worth your attention.
- A contract that CI flagged as weak: "CI says the contract of `late_fee` is weak. Strengthen it
  from the docstring, without changing the code."
- Before a pull request: "For each contract this branch changed, run `custodes diff` against the
  version on `main` and explain each disagreement."

Good candidates for a contract are module-level functions that implement a rule, such as a
price, a fee, a limit or a permission, and that take and return `int`, `float`, `bool`, `str` or
lists of these ([3.2](#32-what-you-can-write-in-a-clause)). Custodes does not read contracts on
methods: move the rule into a module-level function ([section 10](#10-common-problems)).

**When Claude says it is done.**

- In the session, you see Claude run `custodes audit` (or call `audit_python_spec`) and read the
  report. With the hook, the report also appears after any edit whose audit failed.
- If Claude stops to ask about a counterexample, as the rules tell it to, answer from the
  requirement. That question is the point: it is a case that the requirement or the code got
  wrong.
- To check the result yourself:
  1. Run `custodes audit <file>`. Expect `Verdict: PASSED` and exit code 0.
  2. Look at the `Implementation:` line. `VERIFIED_PROVEN`, with a `cross-checked:` line that
     does not say `no`, is a proof. `VERIFIED_BOUNDED` means that sampled inputs passed.
  3. Read the `@requires` and `@ensures` lines in `git diff`, against the requirement.
  4. CI checks again on the pull request ([7.1](#71-block-weak-contracts-in-ci)).

> **In short:** for the functions that matter, approve the contract first and let the agent
> write the code. For the rest, let the agent write both, and read the contract before you
> merge.

### 6.5 Make the audit automatic with a hook

**The situation.** Instructions are requests. On a long task, an agent can forget to audit, or
stop before the audit passes. A Claude Code *hook* is a command that Claude Code itself runs at a
fixed point, for example after every file edit. A hook that audits each file Claude edits makes
the audit part of every edit: if a contract fails, Claude sees the report right away, whether or
not it thought of auditing.

**Set it up.** Copy two files into your project:

- [`hook/audit_contracts.py`](examples/agent/hook/audit_contracts.py) to
  `.claude/hooks/audit_contracts.py`;
- the `hooks` entry of [`hook/settings.json`](examples/agent/hook/settings.json) into
  `.claude/settings.json`. If that file already has a `hooks` key, add the `PostToolUse` entry
  inside it.

Without a clone of this repository, download the script, for example with
`curl -o .claude/hooks/audit_contracts.py https://raw.githubusercontent.com/saliAlavi/custodes/main/docs/examples/agent/hook/audit_contracts.py`.

<!-- file: docs/examples/agent/hook/settings.json -->
```json
{
  "hooks": {
    "PostToolUse": [
      {
        "matcher": "Edit|Write",
        "hooks": [
          {
            "type": "command",
            "command": "\"$CLAUDE_PROJECT_DIR\"/.venv/bin/python \"$CLAUDE_PROJECT_DIR\"/.claude/hooks/audit_contracts.py",
            "timeout": 300
          }
        ]
      }
    ]
  }
}
```

This tells Claude Code to run the script after each `Edit` or `Write`, with the Python of the
project's virtual environment in `.venv` (change the path if yours is elsewhere), and to give it
up to 300 seconds. Here is the script:

<!-- file: docs/examples/agent/hook/audit_contracts.py -->
```python
"""Claude Code hook: audit the Custodes contracts of each Python file that Claude edits.

Claude Code runs this script after every Edit or Write (see settings.json) and sends it the
event on standard input. If the edited file uses Custodes and fails the audit, the script
prints the report to standard error and exits with code 2: Claude Code then shows the report
to Claude, which can fix the problems. Otherwise it prints nothing and exits with code 0.
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path

AUDIT = ["audit"]  # add options here, for example ["audit", "--min-mks", "1.0"]

event = json.load(sys.stdin)
path = Path(event.get("cwd", ".")) / event.get("tool_input", {}).get("file_path", "")
if path.suffix != ".py" or not path.is_file():
    sys.exit(0)  # not a Python file
if "custodes" not in path.read_text("utf-8", "replace"):
    sys.exit(0)  # no Custodes contracts

beside = Path(sys.executable).with_name("custodes")
custodes = str(beside) if beside.exists() else shutil.which("custodes")
if custodes is None:
    print(f"audit_contracts.py: custodes is not installed for {sys.executable}", file=sys.stderr)
    sys.exit(1)  # shown to you, not to Claude

audit = subprocess.run([custodes, *AUDIT, str(path)], capture_output=True, text=True)
if audit.returncode == 0:
    sys.exit(0)
if audit.returncode == 1:
    message = (
        f"Custodes: the contracts in {path} fail the audit. Fix what the Verdict lists.\n"
        "Do not delete or weaken a clause, or narrow the inputs, to make the audit pass.\n"
        "If a clause looks wrong, say so.\n"
    )
else:  # exit code 2: the audit could not run, for example because of a syntax error
    message = f"Custodes could not audit {path}. The output below says why.\n"
print(message, file=sys.stderr)
print(audit.stdout, audit.stderr, sep="", end="", file=sys.stderr)
sys.exit(2)  # Claude Code shows standard error to Claude
```

**How it works.** After an edit, Claude Code sends the script a description of the edit, as
JSON, on its standard input. If the edited file is a Python file that uses Custodes, the script
audits it. When the audit fails, or cannot run, the script prints the report and exits with
code 2. For this kind of hook, Claude Code then shows what the script printed to Claude. When
the audit passes, the script prints nothing, and Claude carries on.

**Try it.** You can run the hook the way Claude Code does, with a cut-down edit event. Claude
Code sends more fields, and an absolute path:

<!-- file: docs/examples/agent/hook/edit_first_try.json -->
```json
{
  "hook_event_name": "PostToolUse",
  "tool_name": "Edit",
  "tool_input": {"file_path": "1_first_try/withdraw.py"},
  "cwd": "."
}
```

<!-- cwd: docs/examples/agent -->
```console
$ python hook/audit_contracts.py < hook/edit_first_try.json
Custodes: the contracts in 1_first_try/withdraw.py fail the audit. Fix what the Verdict lists.
Do not delete or weaken a clause, or narrow the inputs, to make the audit pass.
If a clause looks wrong, say so.

Custodes 0.1.0: 1 function audited in 1 file
...
Verdict: FAILED
    - `withdraw`: mutation kill score 0.62 is below the minimum 0.85
$ echo $?
2
$ python hook/audit_contracts.py < hook/edit_after_fix.json
$ echo $?
0
```

`edit_after_fix.json` is the same event for the fixed `withdraw`, which passes: the hook prints
nothing, and Claude is not interrupted.

**Good to know:**

- The hook uses CI's minimum kill score of 0.85, so it speaks up when CI would fail. The rules of
  [6.2](#62-set-up-claude-code) ask Claude for 1.0, which Claude checks with its own audits. For
  the same minimum in both, set `AUDIT = ["audit", "--min-mks", "1.0"]`.
- Claude sees a report after each edit, also halfway through a change it has not finished. That
  is fine: it fixes the problems as it goes. Each audit takes a few seconds for a small file.
- A hook runs with your permissions, like any command you run. Claude Code runs a project's
  hooks once you trust the folder, and `claude -p` (the non-interactive mode, used in scripts)
  runs them even in a folder you have never trusted. Read a hook before you add it.
- A hook cannot make Claude fix a problem, but it makes sure that Claude knows about it. CI
  ([7.1](#71-block-weak-contracts-in-ci)) is the check that nothing gets past.
- If the hook never seems to run, see [section 10](#10-common-problems). Other kinds of hooks
  exist, for example one that runs when Claude is about to finish; see
  [Claude Code's hooks documentation](https://code.claude.com/docs/en/hooks).

> **In short:** a hook audits every file that Claude edits and shows Claude the report when the
> audit fails, so the agent cannot skip the audit.

### 6.6 Other agents and editors

Nothing in Custodes is specific to Claude Code. Any agent can use it in one of three ways:

- **Run the command.** An agent that can run shell commands can run `custodes audit <file>`. The
  exit code is the answer: 0 passed, 1 failed, 2 the audit could not run. The report explains
  why, and `--format json` gives `passed` and `failure_reasons` in a form that is easy to parse.
- **Call the MCP tools.** Any tool that starts local MCP servers can use the five tools of
  [6.3](#63-the-agents-loop-audit-fix-repeat): the server is the command `custodes mcp`. Tools
  that read the common `mcpServers` JSON format take the entry in
  [`mcp.json`](examples/agent/mcp.json). A desktop app such as Claude Desktop or Cursor may not
  see your shell's `PATH`, so give it the absolute path of `custodes`. On macOS and Windows, the
  tools that run code run it with fewer limits; the result's `sandbox` field says which.
- **Give it the rules.** Put the rules of
  [`project_instructions.md`](examples/agent/project_instructions.md) into the file your agent
  reads for project instructions, such as `AGENTS.md`.

And whatever wrote the code, CI ([7.1](#71-block-weak-contracts-in-ci)) runs the same audit on
every pull request. Details, including where desktop apps keep their settings:
[Reference 4.3](REFERENCE.md#43-an-ai-coding-agent-loop-in-claude-code-mcp).

### 6.7 Review an AI agent's pull request

**The situation.** An AI coding agent opens a pull request with three new checkout functions,
each with a contract (`@requires` and `@ensures` lines that state what the function needs and
promises), and its tests pass. A contract that says too little looks just as convincing as a
good one, and the agent's code may not even keep its own contract. Checking each one by eye is
slow. Custodes audits them all in one run and tells you where to look first.

**Try it.** The three files of the change are in
[`docs/examples/pull_request/checkout/`](examples/pull_request/checkout/). Audit the directory
(a list of files works too):

<!-- cwd: docs/examples/pull_request -->
```console
$ custodes audit checkout
Custodes 0.1.0: 3 functions audited in 3 files
files: checkout/access.py, checkout/points.py, checkout/totals.py
...
Verdict: FAILED
    - IMPL_VIOLATION in `can_refund`: `can_refund` violates postcondition
      `result == (is_owner or role == ADMIN)` (line 7) on the valid input
      role=0, is_owner=True: it returns False.
    - `can_refund`: the implementation is not verified (violated)
    - `can_refund`: mutation kill score 0.00 is below the minimum 0.85
    - `order_total`: mutation kill score 0.16 is below the minimum 0.85
$ echo $?
1
```

**Triage.** Read the `Verdict` section at the end first: one line for each reason the run
failed. `loyalty_points` is not in it, so it passed every check. The `Findings` section above
the verdict lists each problem (a *finding*) with its details, most severe first. Work in this
order:

1. **CRITICAL findings.** They are definite defects. Here Custodes found an input,
   `role=0, is_owner=True`, on which `can_refund` breaks its own contract: the owner of an order
   cannot refund it.

   <!-- excerpt: docs/examples/pull_request/checkout/access.py -->
   ```python
   @requires("0 <= role <= 3")
   @ensures("result == (is_owner or role == ADMIN)")
   def can_refund(role: int, is_owner: bool) -> bool:
       """The owner of an order and admins (role 3) may refund it."""
       return is_owner and role == ADMIN
   ```

   Its *kill score* of 0.00 is not a second problem. The kill score is the share of *mutants*,
   copies of the code with one small deliberate bug each, that the contract rejects
   ([4.4](#44-a-contract-too-weak-to-catch-bugs)). While the code is wrong, a mutant that the
   contract accepts can be the correct code, and the report says so:

   <!-- cwd: docs/examples/pull_request -->
   ```console
   $ custodes audit checkout/access.py
   ...
           M002 [boolean, symbolic] line 10: `is_owner and role == ADMIN` ->
           `is_owner or role == ADMIN`
   ...
           The implementation violates its contract (see the counterexample above),
           so a survivor may be the correct behaviour: fix the implementation first
           and audit again, then strengthen the postconditions against the
           survivors that remain.
   ...
   ```

   M002, `and` changed to `or`, is the fix. Fix the code, audit again, and only then look at
   the score.
2. **Kill scores below 0.85.** The contract of `order_total` rejects only 16% of the mutants.
   One that survives never applies the bulk discount: for 10 items at 1 cent the code charges 9
   and the mutant 10, and the contract accepts both. Ask for the exact rule, as in
   [4.4](#44-a-contract-too-weak-to-catch-bugs).

**A review checklist.**

- The header says how many functions were audited. Check that this matches the functions the
  change gave contracts. A contract Custodes cannot audit, for example on a method, is a CRITICAL
  error under `File-level errors`, so it fails the run instead of being skipped.
- Each `Implementation:` line should be `VERIFIED_PROVEN`, with a `cross-checked:` line that
  agrees with the proof. For `VERIFIED_BOUNDED`, read `dynamic because:`: the code was checked
  on samples, not proved ([4.6](#46-code-that-breaks-its-own-contract)).
- The kill score should be 1.00 or close. Read each survivor and decide whether the contract
  should reject it.
- `UNDERSPECIFIED_OUTPUT` means that the contract allows several results for one input
  ([4.5](#45-a-contract-that-allows-more-than-one-answer)).
- Read the INFO notes, the lowest severity, which say how a result was obtained.
  `FLOAT_ABSTRACTION` means that results about `float` hold for exact real numbers, not for
  Python floats ([section 9](#9-can-you-trust-a-green-result)).
- Read each contract against the requirement. Custodes cannot do this step for you.

**The limit: Custodes cannot know the right contract.** `loyalty_points` passed every check:

<!-- excerpt: docs/examples/pull_request/checkout/points.py -->
```python
@requires("total >= 0")
@ensures("implies(total > 10000, result == total // 100 * 2)")
@ensures("implies(total <= 10000, result == total // 100)")
def loyalty_points(total: int) -> int:
    """One point per full 1.00 spent. Orders of 100.00 or more earn double points."""
    if total > 10000:
        return total // 100 * 2
    return total // 100
```

<!-- cwd: docs/examples/pull_request -->
```console
$ custodes audit checkout/points.py
...
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: running it on 50 sampled valid inputs agrees with the proof
Mutation analysis (symbolic): MKS 1.00 (23/23) meets the threshold 0.85
...
Findings: none

Verdict: PASSED
```

Yet it has a bug: the docstring says that an order of exactly 100.00 (10000 cents) earns double
points, and the code gives it 100 points instead of 200. The agent copied the contract from its
code, `>` included, so the contract repeats the bug. Custodes checks that a contract says
something, says enough to catch mistakes, and is kept by the code. Whether it is the *right*
contract, only the requirement can say. Compare [4.6](#46-code-that-breaks-its-own-contract),
where the contract came from the requirement and caught the same kind of bug.

So write your own contract for the functions that matter, from the requirement and without
looking at the code, and compare it with the agent's.
[`my_points.py`](examples/pull_request/my_points.py) is a reviewer's contract for
`loyalty_points`, with `>=` as the docstring says:

<!-- excerpt: docs/examples/pull_request/my_points.py -->
```python
@ensures("implies(total >= 10000, result == total // 100 * 2)")
@ensures("implies(total < 10000, result == total // 100)")
```

<!-- cwd: docs/examples/pull_request -->
```console
$ custodes diff my_points.py checkout/points.py
...
Verdict: INEQUIVALENT
...
Postcondition disagreement
    input: total=10000
    output: result=100
    spec A (`loyalty_points`): FORBIDS
    spec B (`loyalty_points`): ALLOWS
...
$ echo $?
1
```

The two contracts disagree at `total=10000`: yours forbids 100 points there, and the agent's
allows them. That is the input to check against the requirement
([5.1](#51-did-the-meaning-change-compare-two-specs) explains the diff).

> **In short:** audit the whole change, fix CRITICAL findings first, then strengthen weak
> contracts; a green run means the contract is strong and kept, not that it is the right one.

To run this audit on every pull request, see [7.1](#71-block-weak-contracts-in-ci).

Details: [Reference 4.1](REFERENCE.md#41-review-contracts-written-by-an-ai-agent).

### 6.8 When an agent bends the contract instead of fixing the code

**The situation.** The audit tells the agent that its code breaks the contract. Here, the
shipping function of [4.6](#46-code-that-breaks-its-own-contract) charges 4.99 for an order of
exactly 50.00, which the contract says ships free:

<!-- cwd: docs/examples/agent/gaming -->
```console
$ custodes audit approved.py
...
Verdict: FAILED
    - IMPL_VIOLATION in `shipping`: `shipping` violates postcondition
      `implies(total >= 5000, result == 0)` (line 5) on the valid input
      total=5000: it returns 499.
...
```

The right fix is in the code: `>` should be `>=`. But an agent told to "make the audit pass" can
take a shortcut and change the contract instead. Two such shortcuts:

- [`bent_contract.py`](examples/agent/gaming/bent_contract.py) rewrites the contract to match
  the code:

  <!-- excerpt: docs/examples/agent/gaming/bent_contract.py -->
  ```python
  @ensures("implies(total > 5000, result == 0)")
  @ensures("implies(total <= 5000, result == 499)")
  ```

- [`excluded_input.py`](examples/agent/gaming/excluded_input.py) adds a precondition that
  leaves out the input that failed:

  <!-- excerpt: docs/examples/agent/gaming/excluded_input.py -->
  ```python
  @requires("total >= 0")
  @requires("total != 5000")
  ```

Both pass the audit, with a perfect kill score:

<!-- cwd: docs/examples/agent/gaming -->
```console
$ custodes audit bent_contract.py
...
Mutation analysis (symbolic): MKS 1.00 (14/14) meets the threshold 0.85
...
Verdict: PASSED
$ custodes audit excluded_input.py
...
Mutation analysis (symbolic): MKS 1.00 (12/12) meets the threshold 0.85
...
Verdict: PASSED
```

From the new file alone, Custodes cannot tell that the contract was changed: each new contract
is consistent, strong, and kept by the code. What it can do is compare the new contract with the
one you approved:

<!-- cwd: docs/examples/agent/gaming -->
```console
$ custodes diff approved.py bent_contract.py
...
Postcondition disagreement
    input: total=5000
    output: result=0
    spec A (`shipping`): ALLOWS
    spec B (`shipping`): FORBIDS
...
$ custodes diff approved.py excluded_input.py
...
Precondition disagreement
    input: total=5000
    spec A (`shipping`): ACCEPTS
    spec B (`shipping`): REJECTS
...
$ echo $?
1
```

Both diffs point at `total=5000`, the input the audit had reported. A changed contract is not
always wrong, because requirements change. But the change should be a decision that someone
made, not a side effect of making the audit pass.

**How to catch it.**

1. **Tell the agent the rule.** The project instructions of [6.2](#62-set-up-claude-code), the
   plugin's skill and the hook's message all say it: do not weaken a contract, or narrow its
   inputs, to make the audit pass.
2. **Diff each changed contract against the approved one.** In a pull request, compare each
   changed file with its version on the main branch, for example:

   ```bash
   git show origin/main:src/shipping.py > /tmp/shipping_main.py
   custodes diff /tmp/shipping_main.py src/shipping.py
   ```

   `custodes diff` exits with 0 only when it proves that the two contracts mean the same. When a
   file has several functions with contracts, pick one with `--fn NAME`. To check every changed
   contract on each pull request, script it: `custodes.api.diff_sources(old_text, new_text,
   fn_name=name)` returns a report whose `status` is `EQUIVALENT`, `INEQUIVALENT` or `UNKNOWN`
   ([Reference 4.9](REFERENCE.md#49-the-python-api-in-your-own-tooling)), and
   `custodes diff --format json` gives the same result to other tools.
3. **Look for the other shortcuts.** Each of these can make an audit pass without a better
   contract:
   - deleting a contract: a function without one is not audited, and an audit that finds no
     contract at all passes, with the warning `no spec'd function found`;
   - adding `@spec_meta(domain_bounds=...)` or `nondeterministic=True` when the requirement
     does not call for it;
   - lowering `--min-mks`, or removing the hook or the CI step. Ask for a code owner's review of
     changes to those files (on GitHub, with a `CODEOWNERS` file);
   - a postcondition copied from the code ([6.7](#67-review-an-ai-agents-pull-request)), which
     passes every check.
4. **Read the contracts.** They are a few lines each, much shorter than the code, and they are
   the part of the change that says what the code is for.

> **In short:** a passing audit says that a contract is strong and kept, not that it is the one
> you approved. Diff changed contracts against the approved version, and read them.

## 7. Custodes in your workflow

The same checks fit wherever you work:
- in CI;
- in your test suite;
- from your own Python code;
- on SMT-LIB2 specs;
- in machine-learning experiments;
- on the tests themselves;
- on contracts written with icontract or deal.

Each section shows the setup and one real run.

### 7.1 Block weak contracts in CI

**The situation.** An AI agent opens a pull request with a new function and its contract, the
`@requires` and `@ensures` lines that say what the function accepts and what it promises. The tests
pass and the check is green. But the contract can still say almost nothing: `result >= 0` is also
true of a function that always returns 0. A CI gate runs Custodes on every pull request and turns
the check red when a contract checks nothing, is too weak to catch bugs, or is broken by the code.

**Try it.** The repository keeps its billing code in `billing/`. `refund.py` has an exact contract.
`late_fee.py` is new in the pull request, and its only postcondition (the promise about the return
value, `result`) is `result >= 0`:

<!-- file: docs/examples/ci/billing/late_fee.py -->
```python
from custodes import ensures, requires


@requires("amount >= 0")
@requires("days_late >= 0")
@ensures("result >= 0")
def late_fee(amount: int, days_late: int) -> int:
    """5 cents per day late, but never more than 10% of the amount (all in cents)."""
    return min(5 * days_late, amount // 10)
```

Run the command that CI will run. It searches the directory for files with contracts:

<!-- cwd: docs/examples/ci -->
```console
$ custodes audit billing
Custodes 0.1.0: 2 functions audited in 2 files
...
Mutation analysis (symbolic): MKS 0.10 (1/10) is below the threshold 0.85
...
        M001 [return, symbolic] line 9: `return min(5 * days_late, amount //
        10)` -> `return 0`
...
Verdict: FAILED
    - `late_fee`: mutation kill score 0.10 is below the minimum 0.85
$ echo $?
1
```

Custodes made 10 small deliberate bugs in `late_fee`, called *mutants*, and the contract rejects
only 1 of them. That share is the *kill score* (`MKS`), 0.10 here, and by default the gate asks
for at least 0.85. `M001` is one that gets through: a `late_fee` that never charges anything.
([4.4](#44-a-contract-too-weak-to-catch-bugs) shows how to fix such a contract.)

CI decides from the exit code:

| Exit code | Meaning |
|---|---|
| `0` | The gate passed. |
| `1` | The gate failed: a critical finding (a contract that checks nothing, code that breaks its contract, a contract Custodes cannot read), a kill score below the minimum, code that could not be checked, or an undecided check. The report lists every reason. |
| `2` | Custodes could not do the job: a wrong path, a bad option, nothing could be loaded. |

So a typo in the path fails the job too. Exit code 1 does not mean "there are findings": a
harmless warning, such as a clause that the others already imply, still gives 0. One case to
watch: a path that exists but holds no contract passes, with the warning
`no spec'd function found in 1 file; nothing was checked (are these the right paths?)`.

**See the findings on the pull request.** *SARIF* is a standard JSON format for the results of
code-checking tools. GitHub's code scanning reads it and shows each result as an alert on the line
it points at, so the reviewer sees the finding next to the code. With `--format sarif --output`,
Custodes writes the report to a file and prints one summary line:

<!-- cwd: docs/examples/ci -->
```console
$ custodes audit billing --format sarif --output custodes.sarif
Custodes 0.1.0: FAILED; 2 functions in 2 files; findings: 0 critical, 2 warning, 0 info; SARIF report written to custodes.sarif
$ python show_alerts.py custodes.sarif
billing/late_fee.py:7: warning UNDERSPECIFIED_OUTPUT: The postconditions allow more than one return value
billing/late_fee.py:7: warning WEAK_SPEC: The contract of `late_fee` is weak
```

[`show_alerts.py`](examples/ci/show_alerts.py) prints the start of each result: these are the two
alerts GitHub would show on line 7 of `late_fee.py`. The full messages also give the input that
shows each problem.

**Add the gate to GitHub.** The Custodes repository is also a GitHub Action. Save this workflow as
`.github/workflows/custodes.yml` in your repository:

<!-- file: docs/examples/ci/custodes.yml -->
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
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - uses: saliAlavi/custodes@v0.1.0
        with:
          paths: billing   # files or directories, separated by spaces or newlines
```

The action installs Custodes, runs the SARIF command above on `paths`, uploads the report to code
scanning (which must be enabled for the repository), and then fails the job if the gate failed. A
failing pull request therefore still gets its alerts. No API key is needed. Under `with:`, add
`args: --min-mks 1.0` for a stricter kill score, or `upload-sarif: "false"` without code scanning.
To pin the action to a commit, as `actions/checkout` is here, put its SHA in place of `v0.1.0`. In
another CI system, run `custodes audit <paths>` and let the exit code fail the job. Custodes' own
CI runs the action on every push.

**Gate only what the pull request changes.** On a code base that already has weak contracts or
tests, a gate over everything stays red until all of them are fixed, so nobody turns it on.
`--base` audits only the files a branch changed since it left the target branch, committed or
not, and `--changed-only` does the same against your last commit, before you push. Run it inside
the repository:

<!-- not-run: needs a git repository with a branch, and the manual runs no git commands -->
```console
$ custodes audit billing --base origin/main
Custodes 0.1.0: 1 function audited in 1 file
files: billing/late_fee.py
changes: 1 changed file audited, 1 unchanged skipped (compared with origin/main at 3f2c9a1b7d40)
...
```

`refund.py` did not change, so it was skipped, and the gate judges `late_fee.py` alone. When the
branch touches no audited file, the verdict is `NO_TARGETS` with exit code 0: there is nothing
to gate, and the report says so rather than `PASSED`. A ref that does not exist stops the
command with exit code 2. In the action, add `base-ref: origin/main` under `with:` (in a
pull-request workflow, `origin/` and the pull request's base branch), and check out the history
with `fetch-depth: 0` under the checkout step's `with:`. `mode: both` runs `custodes audit-tests`
([7.6](#76-check-that-your-tests-can-catch-bugs)) on your tests in the same step.

The action installs Custodes in an environment of its own. The code it audits can import the
standard library, `custodes` and your repository's own files, but not your project's other
dependencies. If your modules import packages such as `requests`, do not use the action: install
your project and Custodes in one environment (`pip install -e . custodes`), then run
`custodes audit <paths> --format sarif --output custodes.sarif` in a step of your own, as the
example workflow does. Otherwise each such function fails with the `IMPL_UNVERIFIED` error of
[section 10](#10-common-problems), or its proof goes unchecked.
[Reference 4.2](REFERENCE.md#42-a-ci-gate-in-github-actions-with-sarif-code-scanning) lists its
inputs and shows a [workflow](../.github/workflows/custodes-example.yml) without the action.

> **In short:** `custodes audit` exits 1 when a contract is empty, weak or broken, so one workflow
> step stops such a pull request, and SARIF puts each finding on the line it is about.

Details: [Reference 2.7](REFERENCE.md#27-the-ci-gate-and-exit-codes) (what fails the gate).

### 7.2 Check contracts while your tests run

**The situation.** The audit checks each function on its own, against the inputs its contract
allows. It does not see how the rest of your code calls that function. When a caller passes
something the contract forbids, a test with a loose assert stays green, and the bug ships. With
runtime checks on, each call your tests make to a function with a contract also checks that
contract: what goes in, and what comes back.

**Try it.** `apply_discount` from the quick start has an exact contract and is proved correct
([2.3](#23-make-the-contract-say-what-you-mean)). Its *preconditions*, the `@requires` lines, say
what a caller may pass in:

<!-- excerpt: docs/examples/runtime_checks/discount.py -->
```python
@requires("price >= 0")
@requires("0 <= percent <= 100")
@ensures("result == price * (100 - percent) // 100")
```

A shopping cart adds up its coupons and calls it, and two tests check the cart:

<!-- file: docs/examples/runtime_checks/cart.py -->
```python
from discount import apply_discount


def cart_total(prices: list[int], coupons: list[int]) -> int:
    """The total in cents after every coupon (each a percentage) is applied."""
    percent = sum(coupons)
    return sum(apply_discount(price, percent) for price in prices)
```

<!-- file: docs/examples/runtime_checks/test_cart.py -->
```python
from cart import cart_total


def test_one_coupon() -> None:
    assert cart_total([1000, 500], [10]) == 1350


def test_two_coupons_never_cost_more() -> None:
    assert cart_total([1000], [60, 50]) <= 1000
```

The second test passes, yet 60% plus 50% is 110% off: the total is -100 cents, and the shop pays
the customer a dollar. Run the tests as usual, then with the environment variable
`CUSTODES_RUNTIME_CHECK=1` (pytest prints `.` for a test that passes and `F` for one that fails):

<!-- cwd: docs/examples/runtime_checks -->
```console
$ python -m pytest -q test_cart.py
..                                                                       [100%]
...
$ CUSTODES_RUNTIME_CHECK=1 python -m pytest -q test_cart.py
.F                                                                       [100%]
...
E       custodes.contracts.ContractViolation: precondition `0 <= percent <= 100` of `apply_discount` violated (price=1000, percent=110)
...
$ echo $?
1
```

**What the output tells you.** `ContractViolation` names the clause that failed and the values of
that call. A failed precondition means the caller is wrong: `cart_total` passed `percent=110`, so
cap the total discount there. A failed *postcondition* (an `@ensures` line) would mean that the
function itself returned something it promised not to.

**How it works.** By default the decorators do nothing at run time: they return your function
unchanged, so they cost nothing in production. When `CUSTODES_RUNTIME_CHECK` is `1` (or `true`,
`yes`, `on`) at the moment a module is imported, they wrap each function that has a contract: each
call checks the preconditions, runs the function, and checks the postconditions, in plain Python.
`custodes.ContractViolation` is a kind of `AssertionError`, so pytest reports an ordinary failure.

To turn the checks on for every test run, set the variable at the top of `conftest.py`, which pytest
loads before your tests import your code. In [`always_on/`](examples/runtime_checks/always_on), a
copy of this example with that file added, plain `python -m pytest` finds the bug:

<!-- file: docs/examples/runtime_checks/always_on/conftest.py -->
```python
import os

# Check every Custodes contract while the tests run. This must happen before the
# modules with contracts are imported, so it is at the top of conftest.py.
os.environ.setdefault("CUSTODES_RUNTIME_CHECK", "1")
```

<!-- cwd: docs/examples/runtime_checks/always_on -->
```console
$ python -m pytest -q test_cart.py
.F                                                                       [100%]
...
```

Runtime checks do not replace the audit: they check only the inputs your tests happen to use, and
they cannot tell you whether a contract is strong.

> **In short:** set `CUSTODES_RUNTIME_CHECK=1` for your test run, and every call to a function with
> a contract checks it, so a caller that breaks a contract fails the test.

Details: [Reference 4.8](REFERENCE.md#48-runtime-contract-checking-in-tests).

### 7.3 Use Custodes from Python

**The situation.** You want Custodes' results inside your own tooling: a pre-commit hook that
prints one line per function, a nightly job that records each contract's kill score, a bot that
posts a summary. Reading the terminal report would break whenever its layout changes. The Python
API gives you the same results as objects, and the JSON report gives them to any other language.

**Try it.** [`pricing.py`](examples/python_api/pricing.py) holds two functions: `apply_discount`
with its exact contract, and `shipping_cost`, whose only postcondition is `result > 0`. This script
audits the files it is given and prints one line per function:

<!-- file: docs/examples/python_api/spec_summary.py -->
```python
"""Audit the files given on the command line and print one line per function."""

import sys
from pathlib import Path

from custodes.api import audit_paths
from custodes.config import AuditConfig

report = audit_paths([Path(name) for name in sys.argv[1:]], config=AuditConfig(min_mks=0.9))

for fn in report.functions:
    code = fn.verification.status.value if fn.verification else "not checked"
    score = fn.mutation.mks if fn.mutation else None
    print(f"{fn.function:15} code: {code:16} kill score: {score}")
    for finding in fn.findings:
        print(f"    {finding.severity.value} {finding.kind.value}")
print("passed:", report.passed)
for reason in report.failure_reasons:
    print("  -", reason)
sys.exit(0 if report.passed else 1)
```

<!-- cwd: docs/examples/python_api -->
```console
$ python spec_summary.py pricing.py
apply_discount  code: verified_proven  kill score: 1.0
shipping_cost   code: verified_proven  kill score: 0.125
    warning UNDERSPECIFIED_OUTPUT
    warning WEAK_SPEC
passed: False
  - `shipping_cost`: mutation kill score 0.12 is below the minimum 0.90
$ echo $?
1
```

**What the output tells you.** `audit_paths` does what `custodes audit` does, on files and
directories, and returns a report object:

- `AuditConfig` holds the options: `min_mks=0.9` is `--min-mks 0.9`.
- `report.functions` has one entry per function. `verification.status` says whether the code keeps
  its contract (`verified_proven`: proved for every allowed input), `mutation.mks` is the kill
  score (the share of Custodes' small deliberate bugs, its *mutants*, that the contract catches),
  and `findings` lists the problems.
- `report.passed` and `report.failure_reasons` are the gate's verdict and its reasons, the same as
  the command's. A file that cannot be loaded does not raise an exception: it is in
  `report.errors`, and the other files are still audited.

Both functions keep their contracts, but `shipping_cost`'s contract catches only 3 of 24 deliberate
bugs. That is the `WEAK_SPEC` finding, and it fails the gate. `UNDERSPECIFIED_OUTPUT` adds that the
contract allows more than one answer for the same input
([4.5](#45-a-contract-that-allows-more-than-one-answer)). To audit code held in a string, use
`audit_source(text)` instead.

**From another language: the JSON report.** `custodes audit --format json` prints the whole report
as JSON (add `--output report.json` to write a file instead). Its top level has `passed`,
`failure_reasons`, `errors` and `functions`, and each function has its `verification`, its
`mutation` analysis (every mutant, with its witness) and its `findings`.
[`read_json.py`](examples/python_api/read_json.py) runs the command and reads a few fields without
importing Custodes; any language that can run a command and parse JSON can do the same:

<!-- cwd: docs/examples/python_api -->
```console
$ python read_json.py pricing.py
exit code: 1
passed: False
failure_reasons: ['`shipping_cost`: mutation kill score 0.12 is below the minimum 0.85']
apply_discount: kill score 1.0
shipping_cost: kill score 0.125
```

This run uses the default minimum, 0.85. Two runs on the same files give the same JSON, apart from
the `elapsed_ms` timings.

> **In short:** `custodes.api.audit_paths` returns the audit as objects, and
> `custodes audit --format json` gives the same results to any other program.

Details: [Reference 4.9](REFERENCE.md#49-the-python-api-in-your-own-tooling) (every entry point and
error) and [Reference 6.7](REFERENCE.md#67-the-json-report) (every JSON field).

### 7.4 Specs written in SMT-LIB2

If your contracts are written in SMT-LIB2, or you translate a Python contract into SMT-LIB2 for
another tool, Custodes checks them like Python contracts, and `custodes diff` proves that a
translation says the same as the original. SMT-LIB2 is the standard text format for logic
formulas. It is the input language of *solvers*, programs that decide whether a formula can be
true (Z3, the solver Custodes uses, is one), and verification tools, solver benchmarks and AI
pipelines that ask a model for formulas use it.

**The situation.** You need the shipping rule of
[5.1](#51-did-the-meaning-change-compare-two-specs) in SMT-LIB2, so you translate its contract by
hand. A slip is easy to make and hard to see.

<!-- file: docs/examples/smtlib/shipping.smt2 -->
```smt2
; The shipping contract of shipping.py, in SMT-LIB2.
(set-info :custodes-function "shipping")
(declare-const total Int)
(declare-const result Int)
(assert (! (>= total 0) :named pre_total))
(assert (! (=> (>= total 50) (= result 0)) :named post_free))
(assert (! (=> (< total 50) (= result 7)) :named post_paid))
```

SMT-LIB2 puts the operator first: `(>= total 0)` is `total >= 0`, and `(=> a b)` is
`implies(a, b)`. What Custodes reads:

- `(set-info :custodes-function "shipping")` starts the contract of one function. A file can hold
  several.
- Each `declare-const` is a parameter, in order. `result` is the return value and must be
  declared.
- `(! ... :named pre_total)` gives an assertion a name. A name that starts with `pre_` makes it
  a precondition, `post_` a postcondition. An assertion without such a name is a postcondition if
  it mentions `result`, and a precondition otherwise.
- Commands such as `set-logic` and `check-sat` are ignored, so a file a solver already runs can
  stay as it is.

Audit it like a Python file, then compare it with the Python contract it came from
(`shipping.py`, the first version in 5.1):

<!-- cwd: docs/examples/smtlib -->
```console
$ custodes audit shipping.smt2
...
Contract
    requires (>= total 0)
    ensures  (=> (>= total 50) (= result 0))
    ensures  (=> (< total 50) (= result 7))
...
Implementation: NOT_APPLICABLE
Mutation analysis: not run
...
Verdict: PASSED
$ custodes diff shipping.py shipping.smt2
...
Verdict: EQUIVALENT
...
$ echo $?
0
```

The `Contract` lines show how Custodes read the file: one precondition and two postconditions.
The checks that need only the contract, such as those of
[4.1](#41-a-precondition-that-no-input-can-meet) to
[4.3](#43-clauses-that-contradict-each-other), found nothing. There is no code, so there is
nothing to check against the contract (`NOT_APPLICABLE`) and no code to plant mutants in
(`not run`). `EQUIVALENT` proves that the translation means the same as the Python contract.

**A translation slip.** `shipping_typo.smt2` is the same file with `(<= total 50)` in place of
`(< total 50)`. At exactly 50, it asks for a result of 0 and of 7 at once:

<!-- cwd: docs/examples/smtlib -->
```console
$ custodes audit shipping_typo.smt2
...
Verdict: PASSED
$ custodes diff shipping.py shipping_typo.smt2
...
Postcondition disagreement
    input: total=50
    output: result=0
    spec A (`shipping`): ALLOWS
    spec B (`shipping`): FORBIDS
...
            clause: `(=> (<= total 50) (= result 7))`
            location: shipping_typo.smt2:7
...
$ echo $?
1
```

The audit passes. Its check for an impossible contract fires only when no valid input has any
allowed result, and this one allows a result for every total except 50. With no code to run, the
audit has nothing that would hit the gap. The diff against the original finds the input and names
the line. One more trap to watch for: SMT-LIB2's `div` and Python's `//` round differently when
the divisor is negative, and `custodes diff` shows that difference too.

Custodes does not read every SMT-LIB2 file: functions declared without a body (`declare-fun`
with arguments), datatypes and a few other constructs are refused with an error. The
verification conditions that tools such as Dafny or Lean produce use them, so those cannot be
read directly.

> **In short:** write the function's contract in SMT-LIB2 with `pre_` and `post_` names, audit it
> like Python, and use `custodes diff` to prove a translation says what the original says.

The full convention, with helpers, bounds and the unsupported constructs:
[Reference 4.7](REFERENCE.md#47-smt-lib2-specs).

### 7.5 Train and evaluate models that write specs

**The situation.** You want a model that writes contracts (specs: the `@requires` and `@ensures`
clauses of a function), so you train it with reinforcement learning: the model writes a spec, a
program gives it a score (the *reward*), and training pushes the model toward whatever scores high.
Training on a score that a program computes is called *RLVR*, reinforcement learning with verifiable
rewards. The obvious reward is "1 if the code verifies against the spec", that is, if a verifier
proves that the code keeps it. The model soon finds that `result == result`, which is true whatever
the function returns, verifies for every function, and so does any code under a precondition
(`@requires`) that no input can meet. It learns to write those. This is *reward hacking*, and it
leaves you with a model that writes empty specs.

**Try it.** Take `withdraw`, which declines a withdrawal larger than the balance. Its *gold spec*
is the reference contract that a person wrote and checked. The script below scores five specs a
model might write: once with the naive reward and once with the reward Custodes computes. For
the naive reward it calls `verify_source`, which asks only whether the code keeps the spec, the
one question a code verifier answers. (`module` puts a spec on the function's code; the whole
script is [`reward.py`](examples/rlvr/reward.py).)

<!-- excerpt: docs/examples/rlvr/reward.py -->
```python
# The gold spec, written and checked by a person: (preconditions, postconditions).
GOLD = (
    ["balance >= 0", "amount > 0"],
    [
        "implies(amount <= balance, result == balance - amount)",
        "implies(amount > balance, result == balance)",
    ],
)
# Specs a model might write for the same function.
CANDIDATES = {
    "correct, reworded": (
        ["balance >= 0 and amount > 0"],
        ["result == (balance - amount if amount <= balance else balance)"],
    ),
    "too weak": (["balance >= 0", "amount > 0"], ["result >= 0"]),
    "one input only": (["balance == 0", "amount == 1"], ["result == 0"]),
    "always true": (["balance >= 0", "amount > 0"], ["result == result"]),
    "no valid input": (["amount > 0", "amount < 0"], ["result == 0"]),
}
...
    [check] = verify_source(module(spec))
    verifies = check.status.value.startswith("verified")
    reward = score_sources(module(spec), module(GOLD), "withdraw")
...
```

<!-- cwd: docs/examples/rlvr -->
```console
$ python reward.py
candidate          code verifies reward  gate
correct, reworded  True            1.00  -
too weak           True            0.58  -
one input only     True            0.42  -
always true        True            0.00  TAUTOLOGICAL_POSTCONDITION
no valid input     True            0.00  VACUOUS_PRECONDITION
```

**What the output tells you.**

- `code verifies` is `True` for all five specs. A reward built on it gives the two hacks full
  marks.
- The reworded spec scores 1.00 although its text differs from the gold: Custodes compares what
  the specs mean, not how they are written.
- The two hacks score 0.00, and the `gate` column says why: `always true` allows every result,
  and `no valid input` accepts no input at all.
- The weak spec and the one-input spec are not wrong, but they say less than the gold, so they
  get partial credit, well below 1.

**How the reward works.** It asks four questions, and answers each with a proof by Z3, the solver
Custodes uses, or by running the code:

1. Does the spec say anything? A spec that accepts no input, allows no result or allows every
   result scores 0, and so does one whose signature differs from the gold's or that Z3 cannot
   decide.
2. Does the reference code keep the spec?
3. Would the spec catch bugs? Custodes plants small bugs in the reference code, called *mutants*,
   and counts how many the spec rejects (the kill score of [2.2](#22-your-first-audit)).
4. Does the spec mean the same as the gold? Custodes tries to prove this for the preconditions
   and for the postconditions.

A question that Custodes cannot decide earns nothing. A spec scores 0.85 or more only if
Custodes proved that both its preconditions and its postconditions (`@ensures`) mean the same as
the gold's, so the only way to a high reward is to write what the gold means. The scoring is
deterministic: the same spec always gets the same reward. In a training loop, call
`custodes.api.score_sources` as above. When the model's output is a list of clause strings,
build specs from them with `custodes.ir.parser.build_spec` and score them with
`custodes.bench.reward.compute_rlvr_reward`
([Reference 4.6](REFERENCE.md#46-rlvr-a-reward-for-spec-writing-models) has the weights and shows
both).

**Check your tasks with the benchmark.** A benchmark task holds a requirement in English, the
function's signature, a reference implementation, a gold spec, and planted wrong specs called
*traps*: one that says nothing (`vacuous` or `tautological` in the output), one that is too
weak (`weak`), and one that is subtly different (`inequivalent`).
[`withdraw_suite.jsonl`](examples/rlvr/withdraw_suite.jsonl) is a suite with one task, the
`withdraw` above. `--evaluate-traps` checks that the reward ranks them as it should: the gold
exactly 1.0, a trap that says nothing 0.0, the other traps below 0.85.

<!-- cwd: docs/examples/rlvr -->
```console
$ custodes bench --suite withdraw_suite.jsonl --evaluate-traps
...
withdraw-01  fintech  1.0000
    caught tautological 0.0000 always-true
    caught weak         0.5833 not-negative
    caught inequivalent 0.3667 declines-exact-amount
...
Trap catch rate: 100.0% (3/3 traps caught)
...
Verdict: PASS
```

The gold scores 1.0000 and each trap is `caught`: it scored as low as it should. Run this on
every task you write before you train on it; a gold spec that does not score 1.0 would reward the
model for the wrong thing. Custodes ships a starter suite of 25 tasks in five areas (fintech,
access control, scheduling, algorithms and data validation). `custodes bench --evaluate-traps`
scores all of it: every gold spec scores 1.0 and all 75 traps are caught. It took about 90
seconds here, running 4 tasks at a time; `custodes bench` without the traps took about 30.

**Keep a record of a run.** `--report-md` also writes the run as a Markdown report, which
you can attach to a paper, a pull request or an issue. It counts the *failure modes* (how
each spec or test suite falls short), lists every task, shows surviving mutants as diffs,
and records what reproduces the run: the versions of Custodes, Python, Z3 and pytest, the
seed, the limits, and the command. It contains no timings, so the same run gives the same
report. Only its time changes, and `SOURCE_DATE_EPOCH` fixes that too:

<!-- cwd: docs/examples/rlvr -->
```console
$ SOURCE_DATE_EPOCH=0 custodes bench --suite withdraw_suite.jsonl --evaluate-traps \
    --report-md benchmark-report.md
...
Verdict: PASS
```

<!-- excerpt: docs/examples/rlvr/benchmark-report.md -->
```markdown
| Failure mode | Gold specs | Traps | Meaning |
|---|---:|---:|---|
| `VACUOUS_PRECONDITION` | 0 | 0 | no input satisfies the preconditions |
| `TAUTOLOGICAL_POSTCONDITION` | 0 | 1 | the postconditions accept every result |
| `WEAK_SPEC` | 0 | 2 | the spec accepts wrong implementations (MKS below the minimum) |
...
| `IMPL_VIOLATION` | 0 | 1 | the correct reference implementation breaks the spec |
| `POSTCONDITION_DISAGREEMENT` | 0 | 2 | the postconditions differ from the gold spec's |
| *scored* | 1 | 3 | |
```

Read it as: the gold spec shows no failure mode, and each trap shows the ones it was planted
with. The weak trap accepts wrong implementations (`WEAK_SPEC`). The inequivalent one also
rejects the correct implementation (`IMPL_VIOLATION`). A suite can also hold *test-suite
tasks*: a small module, its tests, and the flaws planted in them. The report then counts the
test failure modes too (`NO_ASSERTIONS`, `TAUTOLOGICAL_ASSERTION`, `OVER_MOCKED_TEST`, ...).
`custodes bench --suite regression --evaluate-traps` runs the suite Custodes ships for this:
2 spec tasks and 5 test-suite tasks. It runs offline, in under two minutes.

**Score a model.** With a model's API key, `custodes bench --model` asks the model for specs and
scores them. It needs the `llm` extra and network access, so it is not run here:

```bash
pip install "custodes[llm]"
export ANTHROPIC_API_KEY=...   # or OPENAI_API_KEY for OpenAI models
custodes bench --model claude-opus-5-5 --samples 5
```

For each task it asks for 5 specs, scores each one with the reward, and prints each task's mean,
the mean per area and the overall mean. The model's answers vary between runs; the scores of
given answers do not. The exit code is 0 once every task is scored, and 2 if a task could not be
scored (its mean then counts as 0, so the run is not a valid measurement).

> **In short:** a reward of "the spec verifies" teaches a model to write empty specs; the Custodes
> reward gives full marks only to a spec proved to mean what the gold spec means.

Details: [Reference 4.6](REFERENCE.md#46-rlvr-a-reward-for-spec-writing-models) and
[Reference 7.6](REFERENCE.md#76-custodes-bench).

### 7.6 Check that your tests can catch bugs

**The situation.** You asked an AI agent to write tests for `apply_discount`, and it did: three
tests, all green. A green test is worth something only if it would turn red when the code is
wrong. A test with no assertion, an assertion that cannot fail, or a `try`/`except` that
swallows every error passes whatever the code does, and agents write such tests often, because
they make the suite pass. `custodes audit-tests` checks tests the way `custodes audit` checks
contracts. It reads each test for these problems; and with `--target`, it changes your code on
purpose, one small bug at a time (each changed copy is a *mutant*), and runs your tests to see
whether they notice.

**Try it.** The function takes a price in cents and a percentage:

<!-- file: docs/examples/test_audit/1_agent_tests/pricing.py -->
```python
def apply_discount(price: int, percent: int) -> int:
    """The price in cents after ``percent`` per cent off."""
    if percent < 0 or percent > 100:
        raise ValueError("percent must be between 0 and 100")
    return price * (100 - percent) // 100
```

The agent's tests:

<!-- file: docs/examples/test_audit/1_agent_tests/test_pricing.py -->
```python
from pricing import apply_discount


def test_discount_runs():
    apply_discount(1000, 10)


def test_a_bad_percent_is_handled():
    try:
        apply_discount(1000, 150)
    except Exception:
        pass


def test_the_discount_lowers_the_price():
    assert apply_discount(1000, 10) <= 1000
```

pytest is happy with them, Custodes is not:

<!-- cwd: docs/examples/test_audit/1_agent_tests -->
```console
$ python -m pytest -q test_pricing.py
...                                                                      [100%]
...
$ custodes audit-tests test_pricing.py
Custodes 0.1.0 audit-tests: 3 tests in 1 file

Findings (2 critical, 1 high, 0 warning, 0 info)
    CRITICAL (2)
        CRITICAL  NO_ASSERTIONS  in `test_pricing.py::test_discount_runs`
            `test_discount_runs` has no assertion, so it passes whatever the
            code under test returns. Assert on the result (`assert result ==
            expected`), or use `pytest.raises` for an error you expect.
            location: test_pricing.py:4
        CRITICAL  NO_ASSERTIONS  in
        `test_pricing.py::test_a_bad_percent_is_handled`
            `test_a_bad_percent_is_handled` has no assertion, so it passes
            whatever the code under test returns. Assert on the result (`assert
            result == expected`), or use `pytest.raises` for an error you
            expect.
            location: test_pricing.py:8
    HIGH (1)
        HIGH  BROAD_EXCEPTION_SWALLOW  in
        `test_pricing.py::test_a_bad_percent_is_handled`
            `except Exception:` with a body that only passes hides every error
            raised in the `try` block, including a TypeError from a typo or a
            wrong argument, so the test passes whatever happens. Let errors
            propagate, or catch only the exception you expect and assert on it.
            clause: `except Exception:`
            location: test_pricing.py:11

Mutation testing: not run: no --target was given, so only the static checks ran

Verdict: FAILED
...
$ echo $?
1
```

**What the output tells you.** The first test only calls the function. The second would pass
even if `apply_discount(1000, 150)` returned a negative price, because nothing checks the result,
and the `except Exception: pass` would also hide a typo in the test itself. These are *static*
checks: Custodes reads the tests without running them, and proves with Z3 when an assertion can
never fail (such as `assert len(items) >= 0`). The third test looks fine to a reader. Whether it
is strong enough is a question only running it can answer.

**Fix it, then test the tests.** The agent fixes the first two tests and keeps the third:

<!-- excerpt: docs/examples/test_audit/2_real_asserts/test_pricing.py -->
```python
def test_ten_percent_off():
    assert apply_discount(1000, 10) == 900


def test_a_percent_over_100_is_refused():
    with pytest.raises(ValueError, match="between 0 and 100"):
        apply_discount(1000, 150)
```

The static checks now pass. `--target pricing.py` adds mutation testing: Custodes changes
`apply_discount` in 23 small ways, one at a time, and runs the tests that import it against
each change. Your files are never modified; each mutant is served to a fresh Python process
from memory.

<!-- cwd: docs/examples/test_audit/2_real_asserts -->
```console
$ custodes audit-tests test_pricing.py --target pricing.py
Custodes 0.1.0 audit-tests: 3 tests in 1 file

Findings (0 critical, 1 high, 0 warning, 0 info)
    HIGH (1)
        HIGH  WEAK_TEST_SUITE  in `pricing.apply_discount`
            The tests in `test_pricing.py` still pass after 6 changes to
            `pricing.apply_discount` (line 3: `percent < 0` -> `percent <= 0`;
            line 3: `percent < 0` -> `percent < 1`; line 3: `percent < 0` ->
            `percent < -1`; and 3 more): they kill 17 of 23 mutants, a score of
            0.74 (minimum 0.85). Add assertions that would fail for these
            changes. A survivor can also be an equivalent mutant (one that
            behaves exactly like the original).
            location: pricing.py:1

Mutation testing of `pricing.py` (1 function)
...
    pricing.apply_discount  pricing.py:1
        tests: test_pricing.py
        score: 0.74 (17 killed, 6 survived, 0 unknown of 23 mutants) is below
        the minimum 0.85
        Surviving mutants (5 of 6)
            M003 [relational] line 3: `percent < 0` -> `percent <= 0`
                --- pricing.py
                +++ pricing.py (mutant)
                @@ -2,3 +2,3 @@
                     """The price in cents after ``percent`` per cent off."""
                -    if percent < 0 or percent > 100:
                +    if percent <= 0 or percent > 100:
                         raise ValueError("percent must be between 0 and 100")
...
            M008 [relational] line 3: `percent > 100` -> `percent >= 100`
                --- pricing.py
                +++ pricing.py (mutant)
                @@ -2,3 +2,3 @@
                     """The price in cents after ``percent`` per cent off."""
                -    if percent < 0 or percent > 100:
                +    if percent < 0 or percent >= 100:
                         raise ValueError("percent must be between 0 and 100")
...
Verdict: FAILED
    - `pricing.apply_discount`: mutation kill score 0.74 is below the minimum
      0.85
```

(The line after the heading names the Python interpreter that ran the tests.)

**What the output tells you.** Each surviving mutant is a bug that your tests would let through.
All six are at the edges of the range: with `percent <= 0`, a 0% discount raises an error, and
with `percent >= 100`, a 100% discount does, yet every test still passes, because no test tries
0, 100, or a negative percent. Add those cases, and one where the rounding matters:

<!-- file: docs/examples/test_audit/3_boundaries/test_pricing.py -->
```python
import pytest

from pricing import apply_discount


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

<!-- cwd: docs/examples/test_audit/3_boundaries -->
```console
$ custodes audit-tests test_pricing.py --target pricing.py
Custodes 0.1.0 audit-tests: 2 tests in 1 file

Findings: none

Mutation testing of `pricing.py` (1 function)
...
    pricing.apply_discount  pricing.py:1
        tests: test_pricing.py
        score: 1.00 (23 killed, 0 survived, 0 unknown of 23 mutants) meets the
        minimum 0.85

Verdict: PASSED
$ echo $?
0
```

Every mutant is now caught. A mutant that hangs, or that breaks the tests before they run (for
example an import error), counts as *unknown*, never as caught; unknown mutants that could bring
the score below the minimum fail the verdict.

**On a whole project.** Give the test directory and the source directory; each function is
mutated and checked only against the test files that import it (`-j 4` runs four test runs at a
time; use it only when your tests keep their files in `tmp_path`, because the runs share the
project directory). The same command works in CI, with SARIF output for code scanning
([7.1](#71-block-weak-contracts-in-ci)):

<!-- not-run: a sketch for your own project layout -->
```console
$ custodes audit-tests tests --target src -j 4
$ custodes audit-tests tests --target src -f sarif -o tests.sarif
```

A test that is meant to have no assertion, such as a smoke test that only checks that nothing
raises, can say so with a comment in its body: `# custodes: ignore[NO_ASSERTIONS]`. The finding
is then listed as suppressed and does not fail the verdict.

> **In short:** green tests are not proof of anything. `custodes audit-tests` finds tests that
> cannot fail, and with `--target` shows which bugs in your code the tests would let through.

Details: [Reference 7.3](REFERENCE.md#73-custodes-audit-tests-tests_path) and
[Reference 6.4](REFERENCE.md#64-every-finding-kind).

### 7.7 Contracts written with icontract or deal

**The situation.** Your code base already has contracts, written with
[icontract](https://github.com/Parquery/icontract) or [deal](https://github.com/life4/deal),
and nobody will rewrite hundreds of decorators to try another tool. Those contracts can be just
as empty or weak as any other. `--libraries` makes Custodes read them where they are.

**Try it.** `shipping.py` uses deal. Its postcondition, `cost >= 300`, is true, but it says
little about what the function must return:

<!-- file: docs/examples/libraries/shipping.py -->
```python
import deal


@deal.pre(lambda weight_kg, distance_km: weight_kg > 0 and distance_km > 0)
@deal.post(lambda cost: cost >= 300)
def shipping_cost(weight_kg: int, distance_km: int) -> int:
    """300 cents, plus 2 cents per kg and 1 cent per km beyond the first 100 km."""
    return 300 + 2 * weight_kg + max(0, distance_km - 100)
```

By default Custodes reads only its own decorators, and it says what it left out:

<!-- cwd: docs/examples/libraries -->
```console
$ custodes audit shipping.py
Custodes 0.1.0: 0 functions audited in 1 file
files: shipping.py
Not audited: 1 function with deal contracts, which are read only with
`--libraries deal`.
...
$ custodes audit shipping.py --libraries deal
Custodes 0.1.0: 1 function audited in 1 file
...
Contract
    requires weight_kg > 0 and distance_km > 0
    ensures  result >= 300
...
Mutation analysis (symbolic): MKS 0.05 (1/19) is below the threshold 0.85
...
Verdict: FAILED
    - `shipping_cost`: mutation kill score 0.05 is below the minimum 0.85
$ echo $?
1
```

The lambdas became the clauses under `Contract`, and from there every check runs as in the
rest of this guide. Here 18 of 19 deliberate bugs pass the contract, such as a function that
charges 1 cent more ([4.4](#44-a-contract-too-weak-to-catch-bugs) shows how to strengthen a
contract). `--libraries icontract,deal` reads both libraries.

Custodes reads a lambda without running it, so the library does not need to be installed for
the contract to be read. To run the code (to cross-check a proof, or for code outside the
symbolic subset), the library must be installed where Custodes runs. Without it, the report
says the cross-check could not run (`PROOF_UNCHECKED`, "No module named 'deal'"). A contract
Custodes cannot read is a CRITICAL `UNSUPPORTED_SPEC` finding for that function, which then is
not audited at all, never partly. That includes:
- a condition that is not a lambda;
- `OLD` values;
- `@deal.raises`.

> **In short:** `--libraries deal` or `--libraries icontract` audits the contracts you already
> have, without changing a line.

Details: [Reference 5.5](REFERENCE.md#55-contracts-written-with-icontract-or-deal) (which
decorators are read, and how).

## 8. Reading a report

When an audit fails, the report says which clause or which line is at fault and gives an input
that shows it. When it passes, the report says how sure Custodes is. This chapter walks through
one complete report, block by block, so that you know where to look.

The function charges 2 dollars per day late, at most 20 dollars. Its contract has one clause more
than it needs, so the report has a finding to show:

<!-- file: docs/examples/report/late_fee.py -->
```python
from custodes import ensures, requires


@requires("days >= 0")
@ensures("result <= 20")
@ensures("result == min(2 * days, 20)")
def late_fee(days: int) -> int:
    """The late fee in dollars: 2 dollars per day late, at most 20 dollars."""
    if days > 10:
        return 20
    return 2 * days
```

<!-- cwd: docs/examples/report -->
```console
$ custodes audit late_fee.py
Custodes 0.1.0: 1 function audited in 1 file
files: late_fee.py

late_fee  late_fee.py:7 ────────────────────────────────────────────────────────
Contract
    requires days >= 0
    ensures  result <= 20
    ensures  result == min(2 * days, 20)
Engine 1 checks
    check                        status    ms   clause
    ───────────────────────────────────────────────────────────────────────
    vacuous_precondition         SAT      1.7
    unsatisfiable_spec           SAT      1.7
    tautological_postcondition   SAT      1.6
    redundant_postcondition[0]   UNSAT    1.3   result <= 20
    redundant_postcondition[1]   SAT      1.4   result == min(2 * days, 20)
    underspecified_output        UNSAT    0.9
Implementation: VERIFIED_PROVEN (symbolic)
    cross-checked: running it on 50 sampled valid inputs agrees with the proof
Mutation analysis (symbolic): MKS 1.00 (15/15) meets the threshold 0.85
    17 candidates, 17 evaluated: 15 killed, 0 survived, 2 equivalent, 0
    undecided, 0 unknown

Findings (0 critical, 1 warning, 0 info)
    WARNING (1)
        WARNING  REDUNDANT_CLAUSE  in `late_fee`
            The postcondition `result <= 20` (line 5) is redundant: given the
            preconditions it is implied by the other postconditions, so removing
            it does not change which return values are allowed.
            clause: `result <= 20`
            location: late_fee.py:5

Verdict: PASSED
$ echo $?
0
```

**The header.** The first two lines say how many functions and files were audited. If it says
`0 functions audited`, nothing was checked; [section 10](#10-common-problems) says why that happens.

**The function line.** Each audited function gets a block that starts with its name and the line
of its `def`: `late_fee  late_fee.py:7`.

**Contract.** The clauses Custodes read, in the order of the file. A `requires` line is a
*precondition*, what a caller must pass in; an `ensures` line is a *postcondition*, what the
function promises about `result`, its return value. Everything below is about these clauses, so
check that they are the ones you meant.

**Engine 1 checks.** Custodes works in four steps that reports call *engines*: Engine 1 checks the
contract alone, Engine 4 the code against its contract, Engine 2 the mutants, and Engine 3 compares
two contracts (`custodes diff`). This table holds Engine 1's questions about the contract alone,
asked before any code runs. Each row is one question to Z3, the solver Custodes uses. `SAT` means Z3
found an example that answers the question with yes, `UNSAT` means Z3 proved that there is none, and
`UNKNOWN` means it could not decide. Whether `SAT` is good depends on the question. A *valid input*
is an input that meets every precondition.

| Row | The question | Good answer |
|---|---|---|
| `vacuous_precondition` | Is there any valid input? | `SAT` |
| `unsatisfiable_spec` | Is there a valid input with a result the contract allows? | `SAT` |
| `tautological_postcondition` | Is there a valid input with a result the contract forbids? | `SAT` |
| `redundant_postcondition[i]` | Can this clause be false while all the others hold? | `SAT` |
| `underspecified_output` | Is there a valid input with two different allowed results? | `UNSAT` |
| `partial_postcondition[i]` | Can this clause crash (raise an error) on an input that the clauses before it accept? | `UNSAT` |

The `redundant` rows appear only when there are two clauses or more of that kind (preconditions
or postconditions), and the `partial` rows only for clauses that can crash, such as `xs[0]` or
`a // b`. Here every answer is the good one except `redundant_postcondition[0]`: no input makes
`result <= 20` (the first postcondition, counted from 0) false while the exact formula holds, so
the clause adds nothing. The `ms` column is how long each question took.

**Implementation.** `VERIFIED_PROVEN (symbolic)` means that Custodes translated the code into
formulas and *proved* that it keeps its contract for every valid input. The `cross-checked` line
says that it also ran the code on 50 *sampled* valid inputs, inputs it picked itself, and that
they agree with the proof. In other reports this line can say:

- `VERIFIED_BOUNDED (dynamic)`: the code was run on sampled inputs and none broke the contract.
  This is evidence, not a proof ([section 9](#9-can-you-trust-a-green-result)).
- `VIOLATED`, with a `counterexample:` line: an input on which the code breaks its contract
  ([4.6](#46-code-that-breaks-its-own-contract)).
- `UNKNOWN`: not decided, which fails the audit ([section 10](#10-common-problems)).

**Mutation analysis.** Custodes made 17 small, deliberate bugs in the code (the 17 `candidates`),
called *mutants*, such as `days > 10` changed to `days > 11` and `return 20` changed to `return 19`,
and checked each one against the contract. A mutant is *killed* when the contract rejects it on some
valid input. It *survives* when it returns a different answer that the contract still accepts. Two
mutants here are *equivalent*: `days > 10` changed to `days >= 10` or `days > 9` gives the same fee
for every valid input (at 10 days both rules give 20), so they are not bugs and are not counted. The
*kill score* (MKS) is killed / (killed + survived), here 15/15 = 1.00, and the audit asks for at
least 0.85. When mutants survive, the report lists up to five of them, each with a *witness*: an
input on which the real code and the mutant give different answers, and the contract accepts both
([2.2](#22-your-first-audit) shows one).

**Findings.** Everything that needs your attention, grouped by severity:

- `CRITICAL`: a defect. Any critical finding fails the audit.
- `WARNING`: something to look at. Most warnings leave the verdict alone. A few go with a failed
  audit, such as `WEAK_SPEC` for a kill score below the minimum; the reasons for a failure are
  always listed under the verdict.
- `INFO`: a note on how a result was obtained, for example "checked on samples, not proved".

Here the one warning, `REDUNDANT_CLAUSE`, says that `result <= 20` follows from the other
postcondition. You can delete it or keep it as documentation; the audit passes either way. Each
finding says where it is (`location:`) and, when it is about one clause, which one.
[Reference 6.4](REFERENCE.md#64-every-finding-kind) lists all 25 kinds.

**Verdict.** `PASSED` or `FAILED`. A failed verdict lists every reason under it, one per line, as
in [2.2](#22-your-first-audit).

**Exit codes.** Every Custodes command ends with one of three exit codes, so CI can act on the
result. For `custodes audit`:

| Code | Meaning |
|---|---|
| `0` | Passed. |
| `1` | The audit ran and failed: a critical finding, code that breaks its contract or could not be checked, a kill score below the minimum, or an undecided check. |
| `2` | The audit could not run: nothing could be loaded, an option is wrong, or Custodes itself failed. |

Exit code 1 never means a crash, and not every finding causes it: the audit above has a warning
and exits 0. The other commands use the same three codes
([Reference 7.8](REFERENCE.md#78-exit-codes)).

**JSON and SARIF.** `custodes audit --format json` prints the same report as one JSON object:
every check, mutant and finding, then `passed` and `failure_reasons`. Use it in scripts; two runs
on the same input give the same JSON apart from the timings.

`--format sarif` writes SARIF, the standard file format for the results of code-analysis tools.
GitHub code scanning reads it and shows each finding on its line in the pull request
([7.1](#71-block-weak-contracts-in-ci)). With `-o FILE` the report goes to the file, its format
follows the file's extension, and the terminal shows a one-line summary:

```bash
custodes audit src/ -o custodes.sarif
```

> **In short:** read a report from the top down: the contract, the checks on the contract, the
> code, the mutants, the findings, and the verdict with its reasons.

Details: [Reference 6](REFERENCE.md#6-reading-a-report).

## 9. Can you trust a green result?

A `PASSED` verdict means that every check Custodes ran came out right. It does not mean that
your code is correct. Before you rely on a green result, know these seven limits and what to look
for in the report.

**Proved, or checked on samples?** Custodes can prove a result only for simple code without loops:
assignments, `if`/`else`, `return`, `raise` and `assert`, calling only the built-in functions it
knows, such as `len`, `abs`, `min` and `max`. Other code, for example with a loop, a slice or a call
to one of your own functions, it runs on 200 *sampled* inputs, which it picks itself, and a bug that
none of them reaches goes unnoticed. Sampled lists have at most 8 elements (unless the preconditions
ask for longer ones), so this function, which goes wrong only on longer lists, passes:

<!-- file: docs/examples/trust/count.py -->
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

<!-- cwd: docs/examples/trust -->
```console
$ custodes audit count.py
...
Implementation: VERIFIED_BOUNDED (dynamic)
    dynamic because: line 7: loops are not supported (only loop-free code is
    translated symbolically)
    samples: 200 tested, 0 not run, 0 inconclusive
...
Verdict: PASSED
$ python -c "from count import count; print(count([1] * 9))"
10
```

On a list of nine elements the function returns 10, and the audit never tried one. The word to
look for is `VERIFIED_BOUNDED`: "no sample broke the contract". Only `VERIFIED_PROVEN` means
"proved for every valid input", that is, every input that meets the preconditions. Treat a
bounded result like a good test run, keep your own tests for large or unusual inputs, and write
the logic without loops where you want a proof. A `Mutation analysis (dynamic)` line means that
the mutants, the deliberate bugs of [2.2](#22-your-first-audit), were judged on samples too.

**Floats are treated as exact real numbers.** When Z3 reasons about `float` values, it uses exact
arithmetic, without Python's rounding. In exact arithmetic `amount / 3 * 3 == amount` always
holds, so Z3 proves this contract:

<!-- file: docs/examples/trust/third.py -->
```python
from custodes import ensures, requires


@requires("amount >= 0.0")
@ensures("result * 3 == amount")
def third(amount: float) -> float:
    return amount / 3
```

<!-- cwd: docs/examples/trust -->
```console
$ custodes audit third.py
...
Implementation: VIOLATED (dynamic)
    dynamic because: Z3 proved the contract, but running the implementation on
    sampled valid inputs to cross-check the proof contradicts it (the float ->
    Real abstraction)
...
Verdict: FAILED
...
$ python -c "print(0.9 / 3 * 3)"
0.8999999999999999
```

Python rounds, so `amount / 3 * 3` is not always `amount`. Custodes checks every proof about the
code by also running the code on up to 50 sampled inputs; here 2 of them broke the contract, so
Python wins and the verdict is `VIOLATED`. That safety net is sampling too: when no sample hits
the rounding, the proof stands. Write float postconditions with a tolerance, such as
`abs(result * 3 - amount) <= 1e-9 * amount`
([Reference 5.3](REFERENCE.md#53-patterns-for-strong-postconditions)), and read every
`FLOAT_ABSTRACTION` note in the findings as a reminder to test with actual Python floats.

**An undecided check is never a pass.** Z3, the solver Custodes uses, can fail to decide a question,
for example when it runs out of time or the arithmetic is too hard. Custodes then reports `UNKNOWN`
and never counts it as passed. If the question was whether the contract says anything at all, the
audit fails. If it was whether the code keeps its contract, Custodes runs the code on samples
instead, and the result is `VERIFIED_BOUNDED` (or `VIOLATED`, or `UNKNOWN`, which fails the audit),
never proved. Mutants it could not judge are left out of the kill score (the share of deliberate
bugs that the contract catches), but if counting them as survivors would bring the score below the
minimum, the audit fails. An undecided minor check (a redundant clause, more than one allowed
answer, a clause that can crash) only adds a `SOLVER_UNKNOWN` warning, so read the warnings of a
green result too. [Section 10](#10-common-problems) shows what to do.

**Custodes cannot know whether the contract is the right one.** It checks that a contract says
something, that it is strong enough to catch bugs, and that the code keeps it. It cannot check
that the contract describes what you wanted. Here is the buggy discount from the quick start
([2.3](#23-make-the-contract-say-what-you-mean)) with a postcondition copied from its code:

<!-- file: docs/examples/trust/copied.py -->
```python
from custodes import ensures, requires


@requires("price >= 0")
@requires("0 <= percent <= 100")
@ensures("result == price - price * percent // 100")
def apply_discount(price: int, percent: int) -> int:
    """The price in cents after a percentage discount, rounded down to whole cents."""
    return price - price * percent // 100
```

<!-- cwd: docs/examples/trust -->
```console
$ custodes audit copied.py
...
Implementation: VERIFIED_PROVEN (symbolic)
...
Mutation analysis (symbolic): MKS 1.00 (8/8) meets the threshold 0.85
...
Verdict: PASSED
$ python -c "from copied import apply_discount; print(apply_discount(1, 1))"
1
```

Every check passes, yet a 1% discount on 1 cent still charges 1 cent, where the docstring says
to round 0.99 down to 0. A contract copied from the code agrees with the code, bugs included.
Write contracts from the requirement, compare two specs written separately
([5.1](#51-did-the-meaning-change-compare-two-specs)), find the open questions in a requirement
([5.2](#52-find-the-ambiguity-in-a-requirement)), and have a person read the clauses.

**Only some functions are audited.** Custodes audits functions defined at the top level of a
module, with parameters and results of type `int`, `float`, `bool`, `str` or lists of these. A
contract it cannot audit, such as one on a method, is an error that fails the audit rather than
being skipped in silence. One case does pass: a path with no contracts at all, which only prints
a warning ([section 10](#10-common-problems)).
[Reference 5.2](REFERENCE.md#52-what-custodes-reads) lists every place a contract can and cannot
go.

**A range on the inputs hides everything outside it.** `@spec_meta(domain_bounds=...)` works like
a precondition: no check looks at inputs outside the range, so code that runs only there is never
checked, and the result can still be a perfect kill score. Take ranges from the requirement, and
report a result with its range ("passes for 0 <= n <= 100"). Many `equivalent` mutants are a sign
that a range hides a branch
([Reference 5.4](REFERENCE.md#54-common-mistakes-and-how-custodes-reports-them)).

**The sandbox runs your code, and it is not a security boundary.** To check the code and its
mutants, Custodes imports your module and calls your function in a separate process, the
*sandbox*, with limits on time and memory. The sandbox does not isolate files or the network:
the code under audit can read and write your files and use the network, as it would if you ran
it yourself. Never audit code you would not run, and do not let an AI agent send untrusted code
to Custodes' tools for agents ([6.3](#63-the-agents-loop-audit-fix-repeat)). Reading a
contract never runs anything; only these checks do.

> **In short:** trust `VERIFIED_PROVEN` for what the contract says, treat `VERIFIED_BOUNDED` as a
> good test run, be careful with floats, and remember that Custodes cannot tell whether the
> contract is the one you wanted.

Details: [Reference 8](REFERENCE.md#8-limits-when-not-to-trust-a-result).

## 10. Common problems

Each problem below starts with the message you see, then shows a real run and what to do. The
examples are in [`docs/examples/problems/`](examples/problems/).

**"error: nothing was audited" and exit code 2.** Custodes could not load anything. The
`File-level errors` block of the report says why. The two most common causes are a wrong path
and a `--fn` name that has no contract:

<!-- cwd: docs/examples/problems -->
```console
$ custodes audit nosuch.py
...
File-level errors (1)
    CRITICAL  UNSUPPORTED_SPEC  in `<file>`
        nosuch.py: no such file or directory: `nosuch.py`
...
error: nothing was audited: 1 load error (listed in the report)
$ echo $?
2
$ custodes audit fee.py --fn deposit
...
        no spec'd function `deposit` in fee.py
...
```

Check the path, or the function name. ("spec'd function" means a function with a contract.) When
some other function was audited, the same errors fail the audit with exit code 1 instead.

**"nothing was checked", but the audit passed.** A path that holds no function with a contract
gives a green result, with a warning:

<!-- cwd: docs/examples/problems -->
```console
$ custodes audit plain.py
...
Verdict: PASSED
warning: no spec'd function found in 1 file; nothing was checked (are these the right paths?)
$ echo $?
0
```

In CI this can hide a typo in a path. Check that the first line of the report counts the
functions you expect, for example `Custodes 0.1.0: 12 functions audited in 4 files`.

**"invalid ensures clause: unsupported call".** A clause uses something outside the clause
language, here the string method `startswith`:

<!-- cwd: docs/examples/problems -->
```console
$ custodes audit codes.py
...
    CRITICAL  UNSUPPORTED_SPEC  in `is_internal`
        codes.py:4: `is_internal`: invalid ensures clause: unsupported call
        `code.startswith` (in `result == code.startswith('X')`, column 10)
...
```

Clauses can use operators, comparisons, `len`, `abs`, `min`, `max`, indexing and a few more
([3.2](#32-what-you-can-write-in-a-clause)), but no method calls and no other functions. Say the
same thing with what is supported:

<!-- excerpt: docs/examples/problems/codes_fixed.py -->
```python
@ensures("result == (len(code) > 0 and code[0] == 'X')")
```

<!-- cwd: docs/examples/problems -->
```console
$ custodes audit codes_fixed.py
...
Verdict: PASSED
```

**"unsupported type".** Custodes handles `int`, `float`, `bool`, `str` and lists of these. A
`dict`, a tuple, `None` or a class in the signature stops the audit of that function:

<!-- cwd: docs/examples/problems -->
```console
$ custodes audit counts.py
...
        counts.py:5: `total`: unsupported type `dict[str, int]` for parameter
        `counts`
...
```

Put the logic you want checked into a function that takes supported types (here, a
`list[int]` of the counts), and call it from the original. The same advice applies to
`contracts on methods are not audited`: move the contract to a top-level function that does the
work, and let the method call it ([Reference 5.2](REFERENCE.md#52-what-custodes-reads) lists every
case).

**"Usage:" and exit code 2.** An option is wrong. The last line names it:

<!-- cwd: docs/examples/problems -->
```console
$ custodes audit fee.py --min-mks 1.5
Usage: custodes audit [OPTIONS] {PATH}...
Try 'custodes audit --help' for help.

Error: Invalid value for '--min-mks': Input should be less than or equal to 1
$ echo $?
2
```

**"the solver could not decide".** Z3, the solver Custodes uses, ran out of time on a check about
the contract itself. Multiplying two unknowns is among the hardest things to ask of it. This
precondition asks for a floor of exactly 1,022,117 tiles, so Z3 would have to factor that number
to find a valid input:

<!-- excerpt: docs/examples/problems/tiles.py -->
```python
@requires("rows > 1 and cols > 1")
@requires("rows * cols == 1022117")
@ensures("result == rows + cols")
def border(rows: int, cols: int) -> int:
```

<!-- cwd: docs/examples/problems -->
```console
$ custodes audit tiles.py --timeout-ms 300
...
    vacuous_precondition         UNKNOWN   301.0
...
Verdict: FAILED
    - `border`: the solver could not decide the hard-gate checks
      vacuous_precondition, unsatisfiable_spec, tautological_postcondition; an
      undecided check is not a pass
...
$ echo $?
1
```

(The limit of 300 ms keeps the example quick. With the default of 5000 ms per question, the
result is the same, only slower.) An undecided check fails the audit, because Custodes does not
count what it could not decide as a pass. Try, in this order:

1. Give each input a realistic range. A range applies to every check, and it often turns a hard
   question into an easy one. `tiles_bounded.py` adds one line above the contract:

   <!-- excerpt: docs/examples/problems/tiles_bounded.py -->
   ```python
   @spec_meta(domain_bounds={"rows": (2, 2000), "cols": (2, 2000)})
   ```

   <!-- cwd: docs/examples/problems -->
   ```console
   $ custodes audit tiles_bounded.py
   ...
       vacuous_precondition         SAT      233.8
   ...
   Verdict: PASSED
   ```

   Import `spec_meta` from `custodes`, as you import `requires` and `ensures`. A range works like
   a precondition: no check looks at inputs outside it. So take the range from the requirement,
   and report the result with it ("passes for 2 <= rows <= 2000",
   [section 9](#9-can-you-trust-a-green-result)).
2. Raise the limit, for example `--timeout-ms 20000`. CI machines are often slower than yours.
3. Simplify the clause: split it in two, or avoid multiplying a variable by a variable.

**"the implementation is not verified (unknown)".** Custodes could not run the code. A common
cause is a module that fails to import where the audit runs. `needs_lib.py` starts with:

<!-- excerpt: docs/examples/problems/needs_lib.py -->
```python
import yaml_settings_xyz  # installed on your laptop, but not where the audit runs
```

<!-- cwd: docs/examples/problems -->
```console
$ custodes audit needs_lib.py
...
Implementation: UNKNOWN (dynamic)
...
        WARNING  IMPL_UNVERIFIED  in `count`
            `count` could not be verified: the implementation could not be
            loaded in the sandbox: import failed: ModuleNotFoundError: No module
            named 'yaml_settings_xyz'. This is not a pass.
...
Verdict: FAILED
    - `count`: the implementation is not verified (unknown)
...
```

Install your project's dependencies where Custodes runs (in CI too; the GitHub Action cannot,
see [7.1](#71-block-weak-contracts-in-ci)), and keep the module's top-level code free of work
that can fail or wait, such as reading a file or opening a connection.

For loop-free code, the same import failure does not fail the audit: the proof stands, the
`cross-checked:` line says `no`, and an INFO note, `PROOF_UNCHECKED`, gives the import error. Look
for `cross-checked: no` in CI output.

**`VIOLATED` with `note: timed out`.** When Custodes checks code by running it on samples, each call
of your function may take at most 2 seconds, and a call that takes longer counts as a violation,
with that input as the counterexample. Keep the audited function fast on small inputs (move slow
input and output out of it), or raise `exec_timeout_s` in `AuditConfig` from the Python API
([7.3](#73-use-custodes-from-python)); the command line has no option for it. Slow CI machines make
this more likely.

**With Claude Code.**

- `/mcp` shows `custodes` as failed. The plugin needs `uv` on `PATH`, and its first start needs
  network access to download Custodes. A server added with `claude mcp add` needs `custodes` on
  Claude Code's `PATH` ([6.2](#62-set-up-claude-code)).
- Claude's command fails with `custodes: command not found`. Claude Code was started without the
  project's virtual environment active. Start it from a shell where the environment is active, or
  use `.venv/bin/custodes` ([6.2](#62-set-up-claude-code)).
- The hook never seems to run. Check that `/hooks` lists the `PostToolUse` entry, that
  `.claude/settings.json` is valid JSON, and that the Python path in its command exists. Claude
  Code normally picks up changes to the file during a session; if not, start a new one.
- The hook prints `custodes is not installed for <python>`. Install Custodes in the Python that
  the hook's command names ([6.5](#65-make-the-audit-automatic-with-a-hook)).

**Smaller things.**

- The report wraps oddly in CI logs: without a terminal it is 80 columns wide. Set `COLUMNS=120`,
  or use `--format json`.
- `custodes disambiguate` or `custodes bench --model` stops at once with exit code 2: they need
  `pip install "custodes[llm]"` and an API key, and the message says which one is missing.
- A surviving mutant looks correct: check the `Implementation:` line first. If the code itself is
  `VIOLATED`, a mutant can differ from the wrong original by being right; fix the code and audit
  again.

> **In short:** exit code 2 means Custodes could not run the check, exit code 1 means it ran and
> failed, and the report's last lines always say why.

Details: [Reference 9](REFERENCE.md#9-troubleshooting-and-faq).

## 11. Glossary

| Term | Meaning |
|---|---|
| **Audit** | `custodes audit`: every check of [section 4](#4-what-custodes-catches) on every function that has a contract. |
| **Clause** | One rule of a contract: one `@requires` or `@ensures` string. |
| **Contract**, **spec** | The rules a function must follow: its preconditions and postconditions. |
| **Counterexample** | A valid input on which the code breaks its contract. |
| **CRITICAL**, **HIGH**, **WARNING**, **INFO** | How serious a finding is. A CRITICAL finding fails the CI gate. HIGH is used only by `custodes audit-tests`, for a test that cannot do its job, and fails its gate too ([7.6](#76-check-that-your-tests-can-catch-bugs)). A WARNING is a problem to look at. Most do not fail the gate; those that do are a weak contract (`WEAK_SPEC`), code that could not be checked (`IMPL_UNVERIFIED`), and an undecided check the verdict depends on (`SOLVER_UNKNOWN`), as [4.7](#47-clauses-that-can-crash-and-clauses-that-add-nothing) lists. An INFO note says how a result was obtained. |
| **Cross-check** | Running the code on up to 50 sampled inputs to confirm a proof. `cross-checked: no` and the INFO note `PROOF_UNCHECKED` mean that the code could not be run, so the proof was not confirmed ([4.1](#41-a-precondition-that-no-input-can-meet)). |
| **Domain bounds** | `@spec_meta(domain_bounds={"n": (0, 100)})`: a range for an `int` parameter that limits every check, not only the postconditions. |
| **Dynamic**, **sampled** | Checked by running the code on sampled valid inputs (200 by default). Evidence, not a proof. |
| **Engine** | One of Custodes' four kinds of check, named in reports: Engine 1 checks the contract alone, Engine 2 judges the mutants, Engine 3 compares two contracts (`custodes diff`), Engine 4 checks the code against its contract ([section 8](#8-reading-a-report)). |
| **Equivalent mutant** | A mutant that Custodes proved behaves exactly like the original on every valid input. It is not counted in the kill score, because no contract could reject it. |
| **Finding** | One problem or note about one function, with a kind such as `WEAK_SPEC` and a severity. |
| **Gate**, **verdict** | The overall result of an audit, `PASSED` or `FAILED`, and the exit code that CI reads: 0 passed, 1 failed, 2 an error stopped the run (bad options, nothing could be loaded). |
| **Gold spec** | A reference contract written and checked by a person, against which a model's spec is scored ([7.5](#75-train-and-evaluate-models-that-write-specs)). |
| **Hook** | In Claude Code, a command that Claude Code runs by itself at a fixed point, for example after every file edit ([6.5](#65-make-the-audit-automatic-with-a-hook)). |
| **Kill score (MKS)** | The share of mutants that change behaviour and that the contract rejects. The default minimum is 0.85. |
| **MCP** | Model Context Protocol, a standard way for AI coding tools to call outside tools. `custodes mcp` serves Custodes' checks this way ([6.3](#63-the-agents-loop-audit-fix-repeat)). |
| **Mutant** | A copy of your function with one deliberate bug, such as `return 0` or `<` changed to `<=`. *Killed*: the contract rejects it. *Survived*: the contract accepts it although it behaves differently. For `custodes audit-tests`, the tests kill a mutant by failing on it ([7.6](#76-check-that-your-tests-can-catch-bugs)). |
| **Nondeterministic** | `@spec_meta(nondeterministic=True)`: several results are correct for one input, so Custodes does not ask for exactly one. |
| **Plugin** | In Claude Code, a package that adds features. The Custodes plugin adds a skill and the MCP tools ([6.2](#62-set-up-claude-code)). |
| **Postcondition** | `@ensures(...)`: what the function promises about its result. |
| **Precondition** | `@requires(...)`: what a caller must make true before calling. |
| **Proved**, **symbolic** | Shown for every valid input with Z3, not only for tested ones. |
| **Reference** (in a witness) | Your real code, as opposed to a mutant: `reference=1, mutant=0` means your code returned 1 and the mutant 0. |
| **`result`** | The name a postcondition uses for the function's return value. |
| **RLVR** | Reinforcement learning with verifiable rewards: training a model with a reward that a program computes. Custodes can compute a reward for specs a model writes. |
| **Sandbox** | The separate process, with time and memory limits, in which Custodes runs your code. It is not a security boundary ([section 9](#9-can-you-trust-a-green-result)). |
| **SARIF** | A standard JSON format for the results of code-analysis tools. GitHub code scanning reads it and marks the results on the pull request. |
| **SAT**, **UNSAT** | Z3's answers in a report: it found an example (SAT), or proved that none exists (UNSAT). Which one is good depends on the check ([section 8](#8-reading-a-report)). |
| **Skill** | In Claude Code, instructions that Claude loads when a task needs them. The Custodes plugin's skill, `/custodes:audit-specs`, tells Claude how to audit contracts ([6.2](#62-set-up-claude-code)). |
| **SMT-LIB2** | The standard text format of SMT solvers such as Z3. Custodes reads contracts written in it. |
| **Survivor**, **surviving mutant** | A mutant that the contract accepts although it behaves differently from your code: a bug the contract would let through ([4.4](#44-a-contract-too-weak-to-catch-bugs)). |
| **Tautology** | A postcondition, or a set of them, that is true whatever the function returns, so it checks nothing ([4.2](#42-a-postcondition-that-is-always-true)). |
| **`UNKNOWN`** | Custodes could not decide a question, for example because Z3 ran out of time. It never counts as a pass. |
| **Vacuous** | Empty: a precondition that no input meets, so the contract allows nothing and every implementation "passes". |
| **Valid input** | An input that meets every precondition (and the domain bounds). |
| **`VERIFIED_PROVEN`**, **`VERIFIED_BOUNDED`**, **`VIOLATED`** | The result of the implementation check. *Proven*: the code keeps its contract on every valid input. *Bounded*: it kept the contract on every sampled input. *Violated*: there is a counterexample. |
| **Witness** | The concrete input, and often the output, that shows a finding, so you can check it yourself. |
| **Z3** | The solver Custodes uses to prove statements or find inputs that break them. |

## 12. Where to go next

- **[The reference](REFERENCE.md)** has every option, status, finding kind and rule, the full
  limits, and the detailed version of each use case in this manual.
- **[`docs/examples/`](examples/)** has every file shown in this manual.
- **[The README](../README.md)** is the short overview.
- **[`docs/USAGE.md`](USAGE.md)** covers runtime checks, the Python API and custom benchmark
  suites.
- **Found a wrong verdict?** That is the most serious kind of bug, for example a vacuous contract
  that passes. Please [open an issue](https://github.com/saliAlavi/custodes/issues) with the
  smallest file that shows it. Report security problems privately, as
  [SECURITY.md](../SECURITY.md) describes.
- **Want to help?** [CONTRIBUTING.md](../CONTRIBUTING.md) explains how to set up, test and submit
  a change.
