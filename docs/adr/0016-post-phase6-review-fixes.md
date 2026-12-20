# ADR 0016: Fixes from the post-Phase-6 review (amends ADR 0013, ADR 0014 and ADR 0015)

## Context
After Phase 6 a fixer changed core code that no independent reviewer had examined: cancellation,
the seeded sampler, CLI output and the MCP server. A second adversarial review ran on 2026-12-17 in
four areas: cancellation, sampler and engines, CLI output, and MCP end to end. Each area had its own
verifier that tried to refute every finding by re-running it in fresh processes.

- 16 findings were reported; 15 were confirmed and fixed, each with a regression test that fails
  without the fix.
- CANCEL-3 was refuted. After EOF, `main()` returns after its 30 s grace, as documented. The
  process lingered only because the abandoned work itself was not cancellable, which is CANCEL-1.

Three findings were major:
- **SAMP-1.** The seeded sampler never produced integer magnitudes between about 2^17 and 2^48 in
  64-bit domains. Overflow bugs at 24 and 32 bits were missed (`VERIFIED_BOUNDED` for an
  implementation that raises `OverflowError` at 2^23).
- **CANCEL-1.** A cancelled MCP call kept the engine lock for as long as pure-Python clause
  evaluation took: 51 s in the reproduction, minutes in bad cases.
- **CANCEL-5.** A failed or cancelled call's Z3 terms in Z3's main context were freed on another
  thread while the next call built terms. In the verifier's stress probe this corrupted the heap
  (`malloc(): corrupted top size`, `double free or corruption`).

## Decision
1. **Cancellation is cooperative everywhere a call can spend time (amends ADR 0015 §6).**
   - `ir.evaluator.evaluate` checks the token on entry, and its quantifier loop checks it every
     `CANCEL_CHECK_INTERVAL = 4096` indices. This covers Engine 4's post-checks, Engine 2's
     concrete checks and the sampler's precondition filter.
   - `solver._run` interrupts the query's private Z3 context every `INTERRUPT_REPEAT_S = 5 ms`
     from a daemon thread, from the cancellation until `check()` returns. The thread is joined
     afterwards. Z3 5.5 drops an interrupt that arrives before `check()` installs its handler,
     so a single interrupt could be lost (CANCEL-4).
   - Every `api` use case checks the token once more before it returns. A cancelled operation
     raises `OperationCancelled` and never returns a verdict (CANCEL-2).
2. **The MCP server frees a failed call's Z3 objects inside the lock (CANCEL-5).**
   - Every failure of a call (cancellation, user error, tool error, bug) becomes a plain message
     while `_ENGINE_LOCK` is still held. The exception's frames (including `__cause__`,
     `__context__` and exception groups) are cleared and `gc.collect()` runs, so main-context
     terms are released by the thread that owns the engine.
   - The `ToolError` is raised, unchained, only after the lock is released.
   - Z3's concurrent `dec_ref` mode was not used, because deferred reference counting could change
     term ids and so results.
3. **Queued calls do not starve the stdio transport (MCP-E2E-1).** Tool work runs on its own
   `anyio.CapacityLimiter(1)`. Calls waiting for the engine wait in the event loop, not in the
   default 40-token thread limiter that the stdio transport also needs. Before this fix, 39 queued
   calls froze pings, cancellations and EOF handling until the running call finished.
4. **Request ids (MCP-E2E-2).** A request whose id is neither a string nor an integer (`2.0`,
   `null`, `true`, `{}`) gets JSON-RPC error -32600 instead of being dropped silently. Integral
   floats are echoed as integers; anything else as `null`.
5. **Sampler distributions (amends ADR 0014).**
   - **`int`:**
     - 15% range ends;
     - 30% small offsets around the point closest to 0;
     - 35% log-uniform bit sizes (every byte size of a wide domain is reached);
     - 10% fixed-width limits `±2**k ± 1` for k in 7, 8, 15, 16, 31, 32, 53, 63, 64;
     - 10% uniform.
   - **`float`:**
     - tiny specials (`±eps`, `2**-149`, `2**-126`, `±1e-300`, `±float_info.min`, `±5e-324`);
     - 12% log-uniform binary exponents down to -1073;
     - an overflow-safe uniform draw;
     - integer bounds clamped to the float range, so a `default_int_bound` beyond it still
       works (SAMP-3).
   - **Repeats:** a parameter repeats an earlier parameter's value of the same type and bounds
     with probability 0.15.
   - Sampling stays a deterministic function of the spec, the config and the seed, but the same
     seed now gives different inputs than the Phase 6 version did.
6. **Engine 2's `SYMBOLIC_FALLBACK` (ENG2-1)** says "none ran (why)" when no input could run, as
   Engine 4's already did. `details.samples` counts the inputs that actually ran, and
   `details.not_run_samples` gives the rest.
7. **CLI robustness (amends ADR 0013 §1 and §5, and ADR 0015 §8).**
   - **Paths:** `audit` also reports a path it cannot stat or read (`EACCES`, `ENAMETOOLONG`, an
     unreadable directory) as a CRITICAL `UNSUPPORTED_SPEC` finding ("cannot read `p`: …"), and
     the other paths are still audited. Typer no longer pre-checks readability (CLI-1, CLI-2).
   - **Broken pipe:** output into a closed pipe raises `errors.OutputClosedError`, which gives an
     `error:` line and exit 2, never exit 1, which means "the gate failed" (CLI-3). For `--help`
     this uses a heuristic (`terminal.StdoutWatch`): Click and Rich replace `sys.stdout` or
     fd 1 when they hit a broken pipe, and that is detected after their exit 1.
   - **No stdout** (`sys.stdout is None`, e.g. `>&-`): nothing is written in any format (CLI-5).
   - **`surrogateescape` streams** (C/POSIX locale, UTF-8 mode off) also get a tolerant handler.
     File-name bytes that were escaped on input are written back raw; any other character the
     stream cannot encode is backslash-escaped (CLI-4).

## Alternatives
- **`os._exit` after the shutdown grace (CANCEL-3's suggestion).** Not needed: with the
  checkpoints above, cancelled work stops within a fraction of a second. `main()` already bounds
  its own wait, as documented.
- **Daemon threads for engine work.** Rejected: an interpreter exit could then kill a call in the
  middle of a sandbox run without cleanup.
- **Z3 concurrent `dec_ref`.** Rejected (see 2).

## Consequences
- A cancelled, abandoned or failed MCP call frees the server within a fraction of a second in
  every reproduced scenario: Z3 query, sandbox run, Python clause checks, and queued calls.
- Dynamic checks now reach every integer byte size and tiny float magnitudes. The reviewer's
  planted overflow and underflow bugs are reported `VIOLATED`. The bench still scores 25/25 gold
  specs 1.0 and catches 75/75 traps.
- Two documented sampler limits remain, and some bugs need inputs outside them:
  - strings are printable ASCII only;
  - lists have at most 8 elements.

  A bug that needs a non-ASCII string or a list of 9 or more elements is not found dynamically.
- One test failure was not explained. During the fixer's first full run on a near-final tree,
  which ran at the same time as the bench, `test_the_random_seed_drives_the_generated_inputs`
  failed once. Two same-seed draws in one process differed in a Z3-produced sample. It did not
  recur in the fixer's 5 later runs, in the lead's 30-spec in-process perturbation probe, or in
  the lead's final gate run concurrently with the bench. The final code has no clock-dependent
  logic in the sampler, and its interrupter cannot reach a query outside a cancellation scope.
  The cause may have been an intermediate version of the interrupter, but that is not confirmed.
