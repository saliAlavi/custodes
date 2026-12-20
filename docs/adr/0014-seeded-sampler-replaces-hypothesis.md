# ADR 0014: A seeded pseudo-random source replaces Hypothesis in input sampling

## Context
`engines/sampling.py` produces the valid inputs that Engines 2 and 4 run in dynamic mode. Up to
Phase 5 its fourth source was Hypothesis with `derandomize=True` and `database=None`. SPECS.md §2
and §6 describe Hypothesis-based fuzzing, and `hypothesis` was a core dependency.

The Phase 6 adversarial review of the MCP server (finding MCP-1) showed that the samples, and with
them the *verdict*, depended on which unrelated modules the process had imported.

Hypothesis 6.171.0 adds literal constants from every "local" module in `sys.modules` (any module
outside site-packages and the standard library) to its generation pool:
`hypothesis.internal.conjecture.providers._get_local_constants`. It does this even under
`derandomize=True` and `database=None`, and offers no public setting to turn it off. The only
exemption in its source is emscripten.

The lead reproduced this outside SpecAudit on 2026-12-12. A derandomized
`st.integers(0, 10_000)` drew a different sequence after importing an unrelated module containing
`MAGIC = 7331`, and that sequence contained 7331, which it had not before. Inside SpecAudit the
fixer's regression test shows the consequence. Importing a module that contains `777` turned a
`VERIFIED_BOUNDED` verdict into `VIOLATED x=777`.

The same review found two more problems:
- Hypothesis wrote a `.hypothesis/constants/` cache into the working directory (MCP-7). For
  `specaudit mcp` launched by an agent, that is the user's project.
- Derandomized draws are keyed on the test function, not on `AuditConfig.random_seed`, so
  `--seed` did not affect this source (critic gap G12).

SpecAudit's purpose is deterministic verdicts. A verdict that depends on unrelated imports breaks
that, and so breaks the determinism requirement of SPECS.md §2.

## Decision
- Source 4 of the sampler is a `random.Random` seeded only from `config.random_seed`, with the
  seed `f"specaudit-sampling-random-source:{random_seed}"`. String seeds are hashed with SHA-512,
  independent of `PYTHONHASHSEED`, so the stream is the same in every process.
- It draws values of the parameter types and keeps those that satisfy the preconditions:
  - **`int`:** values near the ends of the range, small magnitudes around the point of the range
    closest to 0, then uniform values.
  - **`float`:** special values, whole numbers, quarters and halves, short decimals, then
    arbitrary floats.
  - **`bool`:** both values.
  - **`str`:** printable-ASCII strings.
  - **Lists:** up to 8 elements, with repeated elements.
- Sources 1–3 (boundary values, boundary-targeted Z3 models, Z3 enumeration) are unchanged.
- The library no longer imports `hypothesis`. It moves from the core dependencies to the `dev`
  dependency group. The test suite still uses it for property-based tests (CLAUDE.md:
  `derandomize=True`).

## Alternatives
- **Keep Hypothesis and patch `_get_local_constants`.** Rejected: it is a private function, the
  patch would be process-global, and any Hypothesis release could change it.
- **Keep Hypothesis and control `sys.modules`.** Rejected: SpecAudit cannot control what a host
  process imports (an MCP server, a test runner, a library caller).
- **Remove the random source and rely on Z3 enumeration only.** Rejected: the random source finds
  inputs that the solver's model ordering rarely produces, such as mid-range values and repeated
  list elements.

## Consequences
- The same spec, implementation and `random_seed` give the same samples in every process.
  `--seed` now changes source 4.
- Nothing is written to the working directory during an audit.
- This deviates from SPECS.md §2 (`hypothesis` as a core dependency) and §6 (Hypothesis fuzzing).
  The behaviour SPECS asks for, diverse and boundary-seeking deterministic samples, is kept.
- After the change, `specaudit bench --evaluate-traps` still scores 25/25 gold specs 1.0 and
  catches 75/75 traps.
- Hypothesis's adaptive shrinking and its database of past failures are not used. They never were:
  the sampler ran with `database=None`, and SpecAudit minimises counterexamples itself.
