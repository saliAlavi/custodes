## What and why

<!-- What does this change, and why? Link the issue it fixes, if any. -->

## Checklist

- [ ] A test that fails without this change comes first (for a bug fix, a test that reproduces
      the bug), and the full suite passes: `uv run pytest -q`.
- [ ] `uv run ruff check src tests`, `uv run ruff format --check src tests` and
      `uv run mypy src/custodes` are clean.
- [ ] No test was weakened, skipped or deleted to make it pass.
- [ ] The project's hard rules still hold (see `CLAUDE.md`): no `eval`/`exec` in `src/`, every
      Z3 query goes through `custodes.solver`, and `UNKNOWN` is never a pass.
- [ ] User-visible changes are in `CHANGELOG.md`; docs (README, `docs/`) are updated; a
      significant decision has an ADR in `docs/adr/`.
