# Contributing to Custodes

Thank you for helping. Custodes is a tool that other tools trust. Its verdicts gate CI and
score reinforcement-learning runs, so correctness comes before features. A wrong verdict, such as
a vacuous spec that passes or an `UNKNOWN` counted as a pass, is the most serious kind of bug.

- **Questions and bug reports:** open an issue. Give the smallest input that shows the problem,
  the command, and the output of `custodes --version`.
- **Security problems:** report them privately, as described in [SECURITY.md](SECURITY.md).
- **Larger changes:** open an issue first, so that the design can be agreed before you write the
  code.

Everyone taking part follows the [code of conduct](CODE_OF_CONDUCT.md).

## Set up

You need Linux (macOS is untested), Python 3.11 or later, and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/saliAlavi/custodes.git
cd custodes
uv sync --all-extras          # the project, the [llm] extra and the dev tools, in .venv
uv run custodes --version
```

Always work through uv (`uv run ...`). Add a dependency only in `pyproject.toml`, then run
`uv sync --all-extras` and commit the updated `uv.lock`.

## Check a change

CI runs all of these on every pull request ([.github/workflows/ci.yml](.github/workflows/ci.yml)):

```bash
uv run ruff check src tests
uv run ruff format --check src tests        # the formatter decides line length
uv run mypy src/custodes                    # strict mode
uv run pytest -q                            # the full suite: real Z3, real subprocesses
uv run pytest -q --cov=custodes --cov-fail-under=85
```

The full suite takes about 8 minutes on an idle machine. While you work,
`uv run pytest tests/test_<area>.py` runs one area and `uv run pytest -m "not slow"` skips the
end-to-end benchmark tests. CI runs the suite on Python 3.11 to 3.15.

## The rules

These are the project's hard rules. The details are in [CLAUDE.md](CLAUDE.md), which also
instructs coding agents.

1. **No `eval` or `exec` in `src/`** (ruff S102 and S307 enforce it). Specs and function bodies
   are handled with the `ast` module. User code runs only in the sandbox worker.
2. **Every Z3 query goes through `custodes.solver.check` or `check_minimized`**, which are seeded
   and time-limited. Handle `SAT`, `UNSAT` and `UNKNOWN` explicitly. `UNKNOWN` is never a pass.
3. **No mocked solvers, stubbed engines or hard-coded verdicts.** Tests use real Z3 and real
   subprocess execution. Only the LLM provider may be faked.
4. **`custodes/__init__.py`, `contracts.py`, `ir/schema.py`, `ir/parser.py` and `ir/evaluator.py`
   do not import `z3`.** User modules and the sandbox worker import them.

And the code standards:

- Full type annotations; `mypy --strict` and ruff are clean.
- Docstrings on every public module, class and function.
- Specific error types from `custodes.errors`.
- No `print` in library code. CLI output goes through `reporting/terminal.py`.

## Tests

- Write the failing test first. For a bug fix, the first test reproduces the bug.
- Tests go in `tests/test_<area>.py`. They test behaviour through the public API, and they are
  deterministic: fixed seeds, Hypothesis with `derandomize=True`, no network. Timing assertions
  use CPU time, never wall-clock time.
- Never weaken, skip or delete a test to make a change pass. If a test is wrong, fix it in its
  own commit and say why.

## Documentation

Update the documentation in the same pull request as the code:

- the [README](README.md), the [manual](docs/MANUAL.md) and the [reference](docs/REFERENCE.md)
  for anything a user sees. Every command the manual shows is run by `tests/test_manual.py`, so
  its outputs must be pasted from a real run (`uv run python tests/manual_examples.py
  docs/MANUAL.md` checks them; the docstring of `tests/manual_examples.py` gives the rules);
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), the engineering contract, for module APIs and
  semantics;
- [CHANGELOG.md](CHANGELOG.md), under the next version, for user-visible changes;
- an ADR in [docs/adr/](docs/adr/) for each significant decision, in particular any deliberate
  deviation from [SPECS.md](SPECS.md). An accepted ADR is not edited. A new one supersedes it.
- [docs/IMPLEMENTATION_LOG.md](docs/IMPLEMENTATION_LOG.md), the ledger, for each completed
  feature.

## Pull requests

Keep a pull request to one change. Use commit messages of the form `type(scope): summary`, with
the reason in the body. The pull request template lists what review checks.

Contributions are accepted under the project's license. By opening a pull request you agree that
your contribution is licensed under [`LICENSE`](LICENSE) (Apache-2.0), as its section 5 also
says, and you confirm that you have the right to license it so. Do not submit code copied from
elsewhere unless its license allows that; say where it came from in the pull request.

## Releasing (maintainers)

The version is declared once, as `__version__` in `src/custodes/__init__.py`. The build reads it
from there. `tests/test_packaging.py` checks that every other place agrees: the package metadata,
`CITATION.cff`, the plugin, its MCP pin, the CHANGELOG heading, and the pins and printed versions
in the README, the manual, the plugin's documents, the example workflow and the bug-report form.

1. Set `__version__` to the new version, for example `0.2.0`.
2. Set the same version in `CITATION.cff` (and add `date-released`), in
   `plugins/custodes/.claude-plugin/plugin.json`, and in the `custodes==` pin of
   `plugins/custodes/.mcp.json`. Then update the documentation that names the old version: the
   README's citation, the `saliAlavi/custodes@v...` refs, the `custodes==` pins and the sample
   output. `uv run pytest tests/test_packaging.py` lists every place still naming the old
   version, and `git grep -n 0.1.0 -- ':!uv.lock' ':!CHANGELOG.md' ':!docs/adr'` finds the rest.
3. In `CHANGELOG.md`, give the version's section its date: `## [0.2.0] - 2027-01-31`.
4. Run the checks above, merge to `main`, then tag and push:
   `git tag -a v0.2.0 -m "Custodes 0.2.0" && git push origin v0.2.0`.

The tag starts [.github/workflows/release.yml](.github/workflows/release.yml). It checks that the
tag, `__version__` and the CHANGELOG agree and runs `tests/test_packaging.py`. Then it builds the
sdist and the wheel, publishes them to PyPI with trusted publishing, and creates the GitHub
release with the CHANGELOG section as its notes. Because the reusable action lives in this
repository, the tag also releases the action (`uses: saliAlavi/custodes@v0.2.0`).

One-time setup before the first release:

- On PyPI, add a *trusted publisher* for the project `custodes`: owner `saliAlavi`, repository
  `custodes`, workflow `release.yml`, environment `pypi`. For a project that does not exist yet,
  use a "pending publisher".
- On GitHub, create the environment `pypi` (Settings > Environments), ideally with a required
  reviewer, and turn on private vulnerability reporting (Settings > Code security).
- After the first release is on PyPI, remove the notes that say it is not, and the GitHub
  install commands that stand in for it:
  `git grep -n -i -e "on PyPI" -e "git+https://github.com/saliAlavi/custodes"` finds them. They
  are in the README, the manual, the reference, the plugin's README and the CHANGELOG. The
  commands around them already use the PyPI package. Then put the PyPI badges back at the top of the README:
  `[![PyPI](https://img.shields.io/pypi/v/custodes)](https://pypi.org/project/custodes/)` and
  `[![Python](https://img.shields.io/pypi/pyversions/custodes)](https://pypi.org/project/custodes/)`.
