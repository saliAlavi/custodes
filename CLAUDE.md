# Custodes – working rules

* Product spec: `SPECS.md`. Engineering contract (module APIs + exact semantics): `docs/ARCHITECTURE.md`.
  Decisions: `docs/adr/`. Ledger: `docs/IMPLEMENTATION_LOG.md`.
* Environment: always use the project venv through uv: `uv run pytest ...`, `uv run mypy src/custodes`,
  `uv run ruff check src tests`, `uv run ruff format src tests`. Never `pip install` globally; add
  dependencies only in `pyproject.toml` followed by `uv sync --all-extras`.
* Hard rules (from SPECS.md §2):
  1. No `eval()` / `exec()` anywhere in `src/` (ruff S102/S307 enforce it). Expressions and function
     bodies are handled with the `ast` module only. Dynamic execution of user code happens only in the
     sandbox worker, which imports the module file with importlib's loader (`spec_from_file_location`
     + `exec_module`; ADR 0017 §6 replaced `runpy.run_path`).
  2. All Z3 queries go through `custodes.solver.check` / `check_minimized` (seeded, time-limited).
     Handle `SAT`, `UNSAT` and `UNKNOWN` explicitly; `UNKNOWN` is never reported as a pass.
  3. No mocked solvers, no stubbed engines, no hard-coded verdicts. Tests use real Z3 and real
     subprocess execution. LLM calls are the only thing tests may fake (behind the provider protocol).
* Code standards: Python 3.11, full type annotations, `mypy --strict` clean, ruff clean (formatter is
  the line-length authority), docstrings on every public module/class/function, specific error types
  from `custodes.errors`, no `print` in library code (CLI output goes through `reporting/terminal.py`).
* `custodes/__init__.py`, `contracts.py`, `ir/schema.py`, `ir/parser.py`, `ir/evaluator.py` must not
  import `z3` (user modules and the sandbox worker import them).
* Tests: `tests/test_<area>.py`, deterministic (fixed seeds, Hypothesis `derandomize=True`), no network.
  Never weaken or delete a test to make it pass; fix the code or explain why the test was wrong.
* Report honestly: when something is not done, not verified, or deviates from SPECS.md, say so.
