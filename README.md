# Custodes

[![CI](https://github.com/saliAlavi/custodes/actions/workflows/ci.yml/badge.svg)](https://github.com/saliAlavi/custodes/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/custodes)](https://pypi.org/project/custodes/)
[![Python](https://img.shields.io/pypi/pyversions/custodes)](https://pypi.org/project/custodes/)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

**Your tests are green. Would they turn red if the code were wrong?**

Custodes answers that question. It puts small bugs into your code on purpose, runs your tests
against each one, and shows you the bugs that nobody noticed. It also finds tests that can never
fail. This matters most when an AI agent wrote the tests, because an agent's goal is often just
to make them pass.

```bash
pip install custodes
custodes audit-tests tests --target src
```

## See it work

Here is a function, and three tests that an AI agent wrote for it:

<!-- file: docs/examples/test_audit/1_agent_tests/pricing.py -->
```python
def apply_discount(price: int, percent: int) -> int:
    """The price in cents after ``percent`` per cent off."""
    if percent < 0 or percent > 100:
        raise ValueError("percent must be between 0 and 100")
    return price * (100 - percent) // 100
```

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

pytest says `3 passed`. Custodes says this:

<!-- cwd: docs/examples/test_audit/1_agent_tests -->
```console
$ custodes audit-tests test_pricing.py --target pricing.py
...
        CRITICAL  NO_ASSERTIONS  in `test_pricing.py::test_discount_runs`
...
        HIGH  BROAD_EXCEPTION_SWALLOW  in
        `test_pricing.py::test_a_bad_percent_is_handled`
...
        score: 0.30 (7 killed, 16 survived, 0 unknown of 23 mutants) is below
        the minimum 0.85
...
                -    if percent < 0 or percent > 100:
                +    if False:
                         raise ValueError("percent must be between 0 and 100")
...
Verdict: FAILED
...
```

Custodes tried 23 small bugs, and **the tests missed 16 of them**. You could delete the check for a
bad percentage, as in the diff above, and all three tests would still pass. The
[manual](docs/MANUAL.md#2-check-your-tests) fixes these tests step by step until every bug is
caught.

## What can I use it for?

| Your situation | Run this |
|---|---|
| [My tests pass, but do they check anything?](docs/MANUAL.md#2-check-your-tests) | `custodes audit-tests tests --target src` |
| [An AI agent writes my code and tests.](docs/AI_AGENTS.md) | the same command, run by the agent itself |
| [I want weak tests to fail the pull request.](docs/MANUAL.md#3-check-every-pull-request) | the same command with `--base origin/main`, [in CI](#in-ci) |
| [A rule must hold for every input, not only the ones I tested.](docs/MANUAL.md#4-check-a-rule-for-every-input) | `custodes audit pricing.py` |
| [Someone rewrote a rule. Does it still mean the same?](docs/MANUAL.md#5-check-that-a-rule-still-means-the-same) | `custodes diff old.py new.py` |

There are [more uses](docs/MANUAL.md#6-more-uses) for icontract, deal and SMT-LIB2 users, and for
people who train models to write specs. Every example can be run: see the
[list of examples](docs/examples/README.md).

### Check a rule for every input

A test checks the inputs you thought of. A *contract* states the rule once, and Custodes looks for
any input that breaks it. The shop's rule here is "orders of 50.00 or more ship free":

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

Tests with orders of 30.00 and 80.00 pass. Custodes finds the order that does not:

<!-- cwd: docs/examples/broken_code/1_wrong -->
```console
$ custodes audit shipping.py
...
Implementation: VIOLATED (symbolic)
    counterexample: total=5000 -> result=499
...
```

An order of exactly 50.00 is charged for shipping, because the code says `>` where the rule means
`>=`. Once that is fixed, Custodes *proves* that the code follows the rule for every order. It also
warns you when the contract itself is too weak to catch bugs.

### With an AI coding agent

Add one rule to your `CLAUDE.md` or `AGENTS.md`, and the agent checks its own work:

```markdown
After you write or change tests, run `custodes audit-tests <test files> --target <the code>`
and fix what it reports, until it passes.
```

For Claude Code there is also a plugin, with two skills and an MCP server. It needs
[uv](https://docs.astral.sh/uv/):

```text
/plugin marketplace add saliAlavi/custodes
/plugin install custodes@custodes
```

The [guide for AI agents](docs/AI_AGENTS.md) has a full set of rules, a hook that checks every
edit, and a way to notice when an agent changes the rule instead of fixing the code.

### In CI

The exit code is 0 when the check passes, 1 when it fails and 2 when it could not run, so any CI
system can use it. This GitHub workflow looks only at the files that a pull request changes, and
fails if their tests leave bugs unnoticed:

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

There is also a GitHub Action, `saliAlavi/custodes@v0.1.0`, which marks each finding on the line it
is about. The [manual](docs/MANUAL.md#3-check-every-pull-request) shows how to use it.

## Install

You need Python 3.11 or later, on Linux, macOS or Windows.

```bash
pip install custodes              # or: uv tool install custodes
```

Everything on this page runs on your own machine. It needs no account and no API key, and it never
changes your files. Two optional commands ask a language model for help
([`disambiguate`](docs/MANUAL.md#find-the-ambiguity-in-a-requirement) and `bench --model`); they
need `pip install 'custodes[llm]'` and an API key.

To check your tests with `--target`, install Custodes in the same environment as your project, or
name that environment's Python with `--python .venv/bin/python`.

## Good to know

- **It does not guess.** A finding comes from a real run of your code or from a proof by the Z3
  solver. If Custodes cannot decide, it says `UNKNOWN`, and that never counts as a pass.
- **The same input gives the same answer.** The seeds are fixed and the reports have no timestamps.
- **It cannot know what you meant.** Custodes can tell you that a test or a contract is weak. It
  cannot tell you that you wrote down the wrong rule.
- **It runs your code.** The checks have time limits, and on Linux also memory limits, but they are
  not a security boundary. Only audit code that you would run anyway
  ([details](SECURITY.md)).
- **Contracts have limits.** They work on typed, module-level functions over `int`, `float`,
  `bool`, `str` and lists of these. Code with loops is tested on sampled inputs, not proved. Test
  audits do not have these limits.

*Quis custodiet ipsos custodes?* Who guards the guards? Tests guard your code, and Custodes checks
the guards.

## Documentation

| Document | Read it for |
|---|---|
| [Manual](docs/MANUAL.md) | Each use, step by step. Start here. |
| [Guide for AI agents](docs/AI_AGENTS.md) | Setting up Claude Code or another agent, and reviewing its work. |
| [Examples](docs/examples/README.md) | Small examples that you can run, listed by situation. |
| [Reference](docs/REFERENCE.md) | Every option, finding, rule and limit. |
| [Python API](docs/USAGE.md) | Calling Custodes from your own scripts. |
| [Changelog](CHANGELOG.md) | What changed in each version. |

## Development

```bash
git clone https://github.com/saliAlavi/custodes.git
cd custodes
uv sync --all-extras
uv run pytest -q -m "not slow"        # leave out -m to run the slow end-to-end tests too
uv run mypy src/custodes
uv run ruff check src tests
```

Bug reports, ideas and pull requests are welcome. The most serious kind of bug is a wrong verdict,
such as a useless test that passes the audit. [CONTRIBUTING.md](CONTRIBUTING.md) explains the
workflow, [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) the design, and [SECURITY.md](SECURITY.md)
how to report a security problem privately. Everyone taking part follows the
[code of conduct](CODE_OF_CONDUCT.md).

## Citation

GitHub's "Cite this repository" button reads [`CITATION.cff`](CITATION.cff). In BibTeX:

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

Copyright 2026 Ali Alavi. Custodes is licensed under the [Apache License 2.0](LICENSE); keep the
[`NOTICE`](NOTICE) file when you redistribute it. Two files are third-party work and keep their own
terms: [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md), adapted from the Contributor Covenant
(CC BY-SA 4.0), and the OASIS SARIF 2.1.0 schema in
[`tests/fixtures/sarif/`](tests/fixtures/sarif/) (Copyright © OASIS Open).
