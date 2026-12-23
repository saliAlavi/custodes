# Custodes manual

**Your checks are green. Would they turn red if the code were wrong?** Custodes finds out, by
putting small bugs into your code on purpose and watching whether anything notices.

This guide starts from situations, not from features. Find yours, and read only that section:

| Your situation | Go to |
|---|---|
| My tests pass, but I am not sure they check anything. | [2. Check your tests](#2-check-your-tests) |
| I want weak tests to fail the pull request. | [3. Check every pull request](#3-check-every-pull-request) |
| A rule (a price, a limit, a permission) must hold for every input. | [4. Check a rule for every input](#4-check-a-rule-for-every-input) |
| Someone rewrote a rule, and it must still mean the same. | [5. Check that a rule still means the same](#5-check-that-a-rule-still-means-the-same) |
| An AI agent writes my code or tests. | [Guide for AI agents](AI_AGENTS.md) |
| I use icontract, deal, SMT-LIB2 or the Python API, or I train models. | [6. More uses](#6-more-uses) |
| I have a report in front of me and do not understand it. | [7. Read the result](#7-read-the-result) |
| Something does not work. | [8. When something goes wrong](#8-when-something-goes-wrong) |

If you are not sure, start with section 2. It takes five minutes, and you need nothing but the
tests you already have.

Every output here comes from a real run, and a test keeps it that way. A line `...` marks lines
that were left out. The files are in [`docs/examples/`](examples/README.md).

## 1. The idea in one minute

You test a smoke alarm with a little smoke, not by noticing that it is quiet. A quiet alarm may
have no battery.

Green tests are a quiet alarm. They may be green because the code is right, or because they check
nothing. Custodes makes the smoke:

1. It makes a copy of your code with one small bug, such as `<` changed to `<=`, or `return 0`.
   This copy is called a **mutant**.
2. It runs your tests against the mutant.
3. If a test fails, good: your tests caught the bug. The mutant is **killed**.
4. If every test still passes, that bug could be in your code today and you would not know. The
   mutant **survived**, and Custodes shows it to you.

It does this for many mutants. The share that your tests catch is the **kill score**. Custodes asks
for at least 0.85.

Your files are never changed. The mutants exist only in memory.

**Install it** with Python 3.11 or later, in the same environment as your project:

```bash
pip install custodes
```

## 2. Check your tests

**The situation.** You asked an AI agent to test a function, or you inherited a test suite. All the
tests pass. Can you rely on them?

Here is the function:

<!-- file: docs/examples/test_audit/1_agent_tests/pricing.py -->
```python
def apply_discount(price: int, percent: int) -> int:
    """The price in cents after ``percent`` per cent off."""
    if percent < 0 or percent > 100:
        raise ValueError("percent must be between 0 and 100")
    return price * (100 - percent) // 100
```

And here are the tests:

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

### Step 1: find the tests that cannot fail

This takes about a second, because Custodes only reads the tests and does not run them:

<!-- cwd: docs/examples/test_audit/1_agent_tests -->
```console
$ custodes audit-tests test_pricing.py
...
        CRITICAL  NO_ASSERTIONS  in `test_pricing.py::test_discount_runs`
            `test_discount_runs` has no assertion, so it passes whatever the
            code under test returns. Assert on the result (`assert result ==
            expected`), or use `pytest.raises` for an error you expect.
            location: test_pricing.py:4
...
        HIGH  BROAD_EXCEPTION_SWALLOW  in
        `test_pricing.py::test_a_bad_percent_is_handled`
...
Verdict: FAILED
...
```

The first test never looks at the result. The second one hides every error. Both would pass if
`apply_discount` returned nonsense. So write what you expect:

<!-- excerpt: docs/examples/test_audit/2_real_asserts/test_pricing.py -->
```python
def test_ten_percent_off():
    assert apply_discount(1000, 10) == 900


def test_a_percent_over_100_is_refused():
    with pytest.raises(ValueError, match="between 0 and 100"):
        apply_discount(1000, 150)
```

### Step 2: find the bugs that the tests miss

These tests look good. Are they? Add `--target` with the code that they test. Custodes now runs the
tests against the mutants:

<!-- cwd: docs/examples/test_audit/2_real_asserts -->
```console
$ custodes audit-tests test_pricing.py --target pricing.py
...
        score: 0.74 (17 killed, 6 survived, 0 unknown of 23 mutants) is below
        the minimum 0.85
...
                -    if percent < 0 or percent > 100:
                +    if percent <= 0 or percent > 100:
...
                -    if percent < 0 or percent > 100:
                +    if percent < 0 or percent >= 100:
...
Verdict: FAILED
...
```

Read each diff as a question: *"If someone made this mistake, which test would tell me?"*

- With `percent <= 0`, a 0% discount raises an error. No test tries 0.
- With `percent >= 100`, a 100% discount raises an error. No test tries 100.

### Step 3: add the missing tests

Each surviving bug tells you which input to add. Here they are 0, 100, a negative percentage, and a
price where the rounding matters:

<!-- excerpt: docs/examples/test_audit/3_boundaries/test_pricing.py -->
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

<!-- cwd: docs/examples/test_audit/3_boundaries -->
```console
$ custodes audit-tests test_pricing.py --target pricing.py
...
        score: 1.00 (23 killed, 0 survived, 0 unknown of 23 mutants) meets the
        minimum 0.85
...
Verdict: PASSED
```

There are fewer tests than before, and now they catch every one of the 23 bugs.

> **Take the expected value from the requirement, not from running the code.** A test that repeats
> what the code does today also repeats its bugs.

### On your own project

```bash
custodes audit-tests tests                      # step 1: quick, only reads the tests
custodes audit-tests tests --target src         # step 2: runs them against mutants
custodes audit-tests tests --target src/pricing.py    # only one module
custodes audit-tests tests --target src --changed-only   # only what you changed since the last commit
```

- **Start small.** Step 2 runs the tests once for each mutant, so a whole project can take a while.
  Begin with one important module, or use `--changed-only`.
- **Make it faster** with `-j 4`, which does four runs at a time. Do this only if your tests do not
  share files in the project folder.
- **Is Custodes installed somewhere else?** Then name the Python that runs your tests:
  `--python .venv/bin/python`.
- **Is a test meant to have no assertion?** Put `# custodes: ignore[NO_ASSERTIONS]` inside it.
- **Must every mutant be caught?** No. Now and then a mutant behaves exactly like your code, and no
  test can catch it. That is one reason why the minimum is 0.85 and not 1.

All options: [reference 7.3](REFERENCE.md#73-custodes-audit-tests-tests_path).

## 3. Check every pull request

**The situation.** Nobody remembers to run a check by hand. You want weak tests to turn the pull
request red, but you cannot stop to fix every old test first.

`--base` solves the second problem: Custodes then looks only at the files that the branch changed.
Save this as `.github/workflows/custodes.yml`:

<!-- file: docs/examples/ci/custodes-tests.yml -->
```yaml
name: Custodes

on: pull_request

permissions:
  contents: read

jobs:
  custodes:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
          fetch-depth: 0   # --base compares with the target branch
      - uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0 # v7.1.0
        with:
          python-version: "3.12"
      - run: pip install -e . pytest custodes
      - run: custodes audit-tests tests --target src --base "origin/$GITHUB_BASE_REF"
```

Change `tests` and `src` to your own folders. In another CI system, run the last two commands. The
exit code decides:

| Exit code | Meaning |
|---|---|
| `0` | Passed, or the pull request changed nothing that Custodes checks. |
| `1` | Failed. The end of the report says why. |
| `2` | Custodes could not do its job, for example because a path is wrong. |

**Show the findings on the changed lines.** The Custodes GitHub Action also sends its report to
GitHub code scanning. In the workflow above, replace the last step with this one, and add
`security-events: write` under `permissions` (for a private repository, also `actions: read`):

```yaml
      - uses: saliAlavi/custodes@v0.1.0
        with:
          mode: audit-tests
          tests: tests
          target: src
          tests-args: --python python   # run the tests with the job's Python, not the action's
          base-ref: origin/${{ github.base_ref }}
```

**Contracts** (section 4) can be checked in the same way. This is the whole workflow for a folder
`billing` with contracts:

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

The action installs Custodes in an environment of its own. If the audited modules import other
packages, run `pip install -e . custodes` and `custodes audit billing` as steps instead.

All inputs of the action:
[reference 4.2](REFERENCE.md#42-a-ci-gate-in-github-actions-with-sarif-code-scanning).

## 4. Check a rule for every input

**The situation.** The shop's rule is "orders of 50.00 or more ship free". Your tests try 30.00 and
80.00, and pass. The first customer whose order is exactly 50.00 pays for shipping.

A test checks the inputs that you thought of. A **contract** states the rule itself, and Custodes
searches *all* inputs for one that breaks it.

### Write the rule

A contract is a few lines above the function:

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

- `@requires` says what a caller may pass in: a total that is not negative.
- `@ensures` says what the function promises. `result` is its return value.
- `implies(a, b)` means "if `a`, then `b`".

Now ask Custodes whether the code keeps the rule:

<!-- cwd: docs/examples/broken_code/1_wrong -->
```console
$ custodes audit shipping.py
...
Implementation: VIOLATED (symbolic)
    counterexample: total=5000 -> result=499
...
Verdict: FAILED
...
```

The **counterexample** is the exact input that goes wrong. For a total of 5000 cents the code
returns 499, because it says `>` and the rule says "or more". Change `>` to `>=`:

<!-- cwd: docs/examples/broken_code/2_fixed -->
```console
$ custodes audit shipping.py
...
Implementation: VERIFIED_PROVEN (symbolic)
...
Verdict: PASSED
```

`VERIFIED_PROVEN` is stronger than a passing test. It means that *no* order breaks the rule.

### Check that the rule says enough

A contract can have the same problem as a test: it can be green and say almost nothing. This one
says that a discounted price is between 0 and the old price:

<!-- excerpt: docs/examples/quickstart/1_weak/discount.py -->
```python
@requires("price >= 0")
@requires("0 <= percent <= 100")
@ensures("result >= 0")
@ensures("result <= price")
def apply_discount(price: int, percent: int) -> int:
    """The price in cents after a percentage discount, rounded down to whole cents."""
    return price - price * percent // 100
```

It sounds right, and the code keeps it. But Custodes also plants bugs here, and asks whether the
*contract* would notice them:

<!-- cwd: docs/examples/quickstart/1_weak -->
```console
$ custodes audit discount.py
...
Implementation: VERIFIED_PROVEN (symbolic)
...
Mutation analysis (symbolic): MKS 0.38 (3/8) is below the threshold 0.85
...
        -> `return 0`
...
            witness: price=1, percent=0 -> reference=1, mutant=0
...
Verdict: FAILED
...
```

(`MKS` is the kill score.) The contract would accept `return 0`, a shop that gives everything away.
So write the rule that the docstring states:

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
```

The better rule finds a real bug at once. 1% off a price of 1 cent is 0.99 cents, which should
round down to 0, but the code rounds the *discount* down and charges the full cent. The vague
contract hid this. [`3_fixed`](examples/quickstart/3_fixed/discount.py) corrects the code, and it
passes.

### Common mistakes in a contract

`custodes audit` checks for all of these. You do not have to ask.

| What went wrong | Example | Custodes says |
|---|---|---|
| [No input is allowed](examples/no_valid_input), so any code is "correct". | `0 < percent < 1` for a whole number | `VACUOUS_PRECONDITION` |
| [The promise is always true](examples/always_true), so it checks nothing. | `balance - amount >= 0`, which never mentions `result` | `TAUTOLOGICAL_POSTCONDITION` |
| [Two promises contradict each other](examples/contradiction), so no code can be right. | an old rule left next to the new one | `UNSATISFIABLE_SPEC` |
| [The promise is too loose](examples/weak_contract) and lets bugs through. | `result >= 0` | `WEAK_SPEC` |
| [A case is missing](examples/several_answers), so two answers are allowed. | a rule for values inside a range, and none for outside | `UNDERSPECIFIED_OUTPUT` |
| [A rule can crash](examples/crash_and_redundant). | `result == stars // votes` when `votes` is 0 | `PARTIAL_CLAUSE` |
| [The code breaks the rule](examples/broken_code). | `>` in place of `>=` | `IMPL_VIOLATION` |

Each link opens the example files, with the mistake and its fix.

### What you can write in a rule

- Numbers and comparisons: `+ - * / // %`, `<`, `<=`, `==`, and chains such as `0 <= x < 10`.
- Logic: `and`, `or`, `not`, `implies(a, b)`, and `x if c else y`.
- `len`, `abs`, `min`, `max`, and indexing such as `xs[0]`.
- Every element of a list, or at least one:

<!-- excerpt: docs/examples/contracts/largest.py -->
```python
@requires("len(xs) > 0")
@ensures("forall('i', 0, len(xs), result >= xs[i])")
@ensures("exists('i', 0, len(xs), result == xs[i])")
def largest(xs: list[int]) -> int:
```

In words: the result is at least as large as every element, and it is one of them.

You cannot call methods or your own functions in a rule. The parameters and the result need type
annotations, and must be `int`, `float`, `bool`, `str` or a list of one of these. The function must
be at the top level of a module, not inside a class. The full list is in
[reference 5.1](REFERENCE.md#51-the-clause-language).

### When is a contract worth it?

Use one where a wrong answer costs money or trust: prices, fees, limits, permissions, dates,
rounding. Move the rule into a small function that takes plain values, and put the contract there.
For everything else, tests are enough.

The decorators do nothing when your program runs normally, so they cost no time in production. Your
program does import `custodes`, though, so it must be installed there too. To avoid that, write the
rules in the docstring instead ([reference 5.2](REFERENCE.md#52-what-custodes-reads)).

## 5. Check that a rule still means the same

**The situation.** Someone "just tidied up" a contract. Or two people wrote a contract for the same
sentence. The texts differ. Do they *mean* the same?

The rule is "shipping is free for orders of 50 or more". Two people wrote it down:

<!-- excerpt: docs/examples/compare/shipping_a.py -->
```python
@ensures("implies(total >= 50, result == 0)")
@ensures("implies(total < 50, result == 7)")
```

<!-- excerpt: docs/examples/compare/shipping_b.py -->
```python
@ensures("implies(total > 50, result == 0)")
@ensures("implies(total <= 50, result == 7)")
```

Each version passes an audit on its own, because the code next to it does the same thing. Comparing
them shows the problem:

<!-- cwd: docs/examples/compare -->
```console
$ custodes diff shipping_a.py shipping_b.py
...
Verdict: INEQUIVALENT
...
    input: total=50
    output: result=0
    spec A (`shipping`): ALLOWS
    spec B (`shipping`): FORBIDS
...
```

Now you have one clear question for the person who owns the rule: "Is an order of exactly 50 free?"

When a rewrite is harmless, Custodes proves it:

<!-- cwd: docs/examples/compare -->
```console
$ custodes diff shipping_a.py refactor_1.py
...
Verdict: EQUIVALENT
...
$ echo $?
0
```

The exit code is 0 only when the two are proved to be the same, so you can use this in a script. To
compare your version with the one on the main branch:

```bash
git show origin/main:src/shipping.py > /tmp/before.py
custodes diff /tmp/before.py src/shipping.py      # add --fn NAME if the file has several contracts
```

This also catches an AI agent that [changed the rule instead of fixing the
code](AI_AGENTS.md#did-the-agent-change-the-rule).

## 6. More uses

Each of these is a short summary. The links go to the details.

### Check contracts while your tests run

**When:** a function is right, but other code calls it wrongly. Here a cart adds up two coupons and
asks for 110% off. The cart's own test is too loose to notice. Set one variable, and every call in
your tests is checked against the contract:

<!-- cwd: docs/examples/runtime_checks -->
```console
$ CUSTODES_RUNTIME_CHECK=1 python -m pytest -q test_cart.py
...
E       custodes.contracts.ContractViolation: precondition `0 <= percent <= 100` of `apply_discount` violated (price=1000, percent=110)
...
```

To turn this on for every test run, set the variable at the top of `conftest.py`, as
[this example](examples/runtime_checks/always_on/conftest.py) does.
[Details](REFERENCE.md#48-runtime-contract-checking-in-tests).

### Contracts written with icontract or deal

**When:** your code already has contracts from [icontract](https://github.com/Parquery/icontract)
or [deal](https://github.com/life4/deal). You do not have to rewrite them:

<!-- cwd: docs/examples/libraries -->
```console
$ custodes audit shipping.py --libraries deal
...
    - `shipping_cost`: mutation kill score 0.05 is below the minimum 0.85
```

[Details](REFERENCE.md#55-contracts-written-with-icontract-or-deal).

### Find the ambiguity in a requirement

**When:** a sentence in a ticket looks clear, but two people could read it differently. Custodes asks
a language model to write several contracts for it, compares them, and turns each disagreement into a
yes-or-no question. It needs `pip install 'custodes[llm]'` and an API key:

```bash
custodes disambiguate \
  --req "Withdraw amount from balance; refuse (return the balance) when it is not covered." \
  --sig "def withdraw(balance: int, amount: int) -> int"
```

[`readings.py`](examples/ambiguity/readings.py) does the same without a model, for contracts that
five people wrote:

<!-- cwd: docs/examples/ambiguity -->
```console
$ python readings.py
...
Questions (3)
    1. When balance=1 and amount=1, should result=0 be allowed?
        cluster 0 ALLOWS, cluster 1 FORBIDS
    2. Should the input balance=0, amount=0 be accepted as valid?
        cluster 0 REJECTS, cluster 2 ACCEPTS
...
```

In plain words: may you withdraw your whole balance, and may you withdraw 0? The command has been
tested with simulated model answers, not yet with a live model.
[Details](REFERENCE.md#45-disambiguate-an-english-requirement-with-an-llm).

### Use the results in your own scripts

**When:** you want a dashboard, a bot or a pre-commit hook. Every command has `--format json`, and
Python code can call Custodes directly:

```python
from pathlib import Path

from custodes.api import audit_paths

report = audit_paths([Path("pricing.py")])
print(report.passed, report.failure_reasons)
```

[Python API](USAGE.md#python-api) and [the JSON report](REFERENCE.md#67-the-json-report).

### Specs in SMT-LIB2

**When:** your specs are files for a solver such as Z3. `custodes audit` and `custodes diff` read
`.smt2` files too, so you can prove that a translation means the same as the Python contract:

<!-- cwd: docs/examples/smtlib -->
```console
$ custodes diff shipping.py shipping.smt2
...
Verdict: EQUIVALENT
...
```

[Details](REFERENCE.md#47-smt-lib2-specs).

### Train and evaluate models that write specs

**When:** you train a model to write contracts. If the reward is "the code verifies", the model
learns to write contracts that say nothing. The Custodes reward does not fall for that:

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

`custodes bench` runs a benchmark of 25 tasks on the same reward.
[The reward](REFERENCE.md#46-rlvr-a-reward-for-spec-writing-models) and
[the benchmark](REFERENCE.md#76-custodes-bench).

## 7. Read the result

**Go to the end first.** The `Verdict` lists every reason why the check failed. Fix them in this
order:

1. `CRITICAL` findings: something is certainly wrong, such as a test that cannot fail.
2. A `counterexample`: the code breaks its contract. Fix this before you look at mutants. While the
   code is wrong, a "surviving mutant" may be the correct code.
3. Surviving mutants: bugs that nobody would notice.

The words that matter most:

| You see | It means |
|---|---|
| `PASSED` / `FAILED` | The overall result. Exit code 0 or 1. |
| `killed` / `survived` | Your tests, or your contract, caught this planted bug, or missed it. |
| `VERIFIED_PROVEN` | Proved for every allowed input. |
| `VERIFIED_BOUNDED` | Tried on 200 sampled inputs, and none failed. Good evidence, but no proof. You get this for code with loops, for example. |
| `VIOLATED` | The code breaks its contract. The counterexample shows where. |
| `UNKNOWN` | Custodes could not decide. This never counts as a pass. |
| `witness` | A concrete input that shows the problem, so that you can check it yourself. |
| `reference` | In a witness: your real code, as opposed to the mutant. |
| `symbolic` / `dynamic` | Decided by logic for all inputs, or by running the code on samples. |

[Reference 6](REFERENCE.md#6-reading-a-report) explains every line and every kind of finding.

### What a green result does not tell you

- **That you wrote the right rule.** If the test or the contract was copied from the code, it agrees
  with the code, bugs included. [This one](examples/trust/copied.py) passes every check and is
  wrong. Write rules from the requirement.
- **That long lists work.** Code with loops is sampled with lists of up to 8 elements.
  [This function](examples/trust/count.py) goes wrong at 9, and passes.
- **That floats are exact.** Proofs treat `float` as exact numbers, but Python rounds. Allow a small
  error in the rule: `abs(result * 3 - amount) <= 1e-9 * amount`.
- **That the code is safe to run.** Custodes runs your code, with limits on time and memory but with
  access to your files and network. Do not use it on code that you would not run yourself.

More: [reference 8](REFERENCE.md#8-limits-when-not-to-trust-a-result).

## 8. When something goes wrong

| You see | Why, and what to do |
|---|---|
| `error: nothing was audited`, exit code 2 | A wrong path, or a `--fn` name without a contract. The lines above the error say which. |
| `nothing was checked`, but it passed | There is no contract at that path. Check the path. |
| `unsupported call` in a clause | A rule calls a method or a function that Custodes does not know. For example, write `len(code) > 0 and code[0] == 'X'` in place of `code.startswith('X')`. |
| `unsupported type` | The function takes a `dict`, a class or something else that contracts do not support. Move the rule into a small function that takes plain values. |
| `the solver could not decide` | The rule is too hard, often because two variables are multiplied. Give the inputs a range with `@spec_meta(domain_bounds={"rows": (2, 2000)})`, or more time with `--timeout-ms 20000`. |
| `the implementation is not verified (unknown)` | Your module could not be imported. Install your project's packages where Custodes runs. |
| `VIOLATED` with `timed out` | One call took more than 2 seconds. Move slow work out of the function. |
| Mutants are `unknown` in `audit-tests` | The tests could not run on that mutant, or took too long. If all of them are, first check that `pytest` runs your tests, then see `--python` in [section 2](#on-your-own-project). |
| A surviving mutant looks correct | Look for `VIOLATED` first. If the code itself is wrong, the mutant can be the fix. |
| Lines wrap badly in a CI log | Set `COLUMNS=120`. |

More: [reference 9](REFERENCE.md#9-troubleshooting-and-faq).

**Is a verdict wrong?** For example, a test that checks nothing passes the audit. That is the most
serious kind of bug. Please [open an issue](https://github.com/saliAlavi/custodes/issues) with the
smallest file that shows it.
