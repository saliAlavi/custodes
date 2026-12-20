# ADR 0015: MCP server design and Phase 6 interface decisions (amends ADR 0006 and ADR 0013)

## Context
Phase 6 adds `specaudit/mcp_server.py`, the stdio MCP server of SPECS.md §8.2 with four tools.
Three reviews ran against it and the rest of the tree:
- an adversarial review of the server through a real MCP client, which confirmed 9 findings;
- a completeness critic against SPECS.md, which reported 14 gaps;
- the lead's review.

ADR 0014 records the largest change, the removal of Hypothesis from sampling. This ADR records the
other decisions that change behaviour, and the documented deviations from SPECS.md.

## Decision
1. **SDK and version floor (amends ADR 0006).**
   - The server uses `mcp.server.mcpserver.MCPServer` from mcp 2.x and falls back to
     `mcp.server.fastmcp.FastMCP` on 1.x.
   - The core dependency is now `mcp>=1.26.0`, not the `mcp>=1.2.0` of SPECS.md §2. Hand checks
     in scratch environments showed:
     - mcp 1.9.4 fails in `build_server` (`Tool.from_function` has no `title` argument);
     - 1.10–1.20 work only with pydantic < 2.14 (with pydantic 2.14 the SDK fails at import);
     - 1.26.0 worked with pydantic 2.14.4, both in memory and over stdio.
   - The test suite runs only against the installed mcp 2.3.0. On 1.x, cancellation was not
     checked, and a parse error for a line that is not JSON gets no reply: the 1.x `JSONRPCError`
     cannot carry `id: null`.
2. **Tools and results.**
   - The four SPECS tools are `audit_python_spec`, `diff_python_specs`, `verify_python_impl` and
     `score_spec_rlvr`.
   - They return pydantic models (`AuditResult`, `DiffResult`, `VerifyResult`, the bench
     `RewardBreakdown`), so the SDK publishes an `outputSchema` and returns `structuredContent`.
   - `AuditResult` adds a field SPECS does not define: `next_steps`. It is an ordered list of what
     to fix: load errors, CRITICAL findings, undecided checks, the implementation's
     counterexample, up to 5 surviving mutants, unclassified mutants, then UNDERSPECIFIED_OUTPUT
     and PARTIAL_CLAUSE warnings.
   - An agent iterates until `passed` is true and `next_steps` is empty. REDUNDANT_CLAUSE is left
     out on purpose: SPECS's own withdraw example carries one, so the example still ends with an
     empty list.
3. **Strict, verbatim arguments.**
   - Unknown argument names are rejected (`additionalProperties: false`).
   - String arguments are taken as sent: the SDK would otherwise parse `fn_name="null"` as JSON
     `null`.
   - `min_mks` must be a JSON number in [0, 1]; `true` and `"0.5"` are rejected.
   - This replaces the SDK's generated argument model and `FuncMetadata`. Those are SDK internals,
     not documented API, so an SDK upgrade can break them; the tests pin the behaviour.
4. **Errors.**
   - Each of these is an MCP tool error (`isError`) with a message that names the argument
     (`source_code:7: …`, `gold_source: …`):
     - a `SpecAuditError` (unparsable source, unknown `fn_name`, incompatible signatures);
     - a source in which nothing has a contract;
     - an unexpected exception.
   - The server never stops because of a tool call.
   - `score_spec_rlvr` follows the reward's own rule instead: an unparsable candidate scores `0.0`
     with `SPEC_PARSE_ERROR`.
5. **One call at a time.**
   - Z3's main context is not thread-safe, and every query re-pins Z3's process-wide seeds.
   - The tools are async: their engine work runs in a worker thread while holding one
     module-level lock. Calls are therefore answered one at a time, and the event loop stays
     responsive.
6. **Cancellation.**
   - New module `specaudit/cancellation.py` provides a `CancellationToken` and a context-local
     scope.
   - A cancelled or abandoned call works as follows:
     - Z3's context is interrupted;
     - `SubprocessExecutor` kills its worker and starts no new one;
     - `api` checks the token between engines and between functions;
     - `errors.OperationCancelled` is raised.
   - `OperationCancelled` is a `BaseException`, so no engine can turn it into a finding. The lock
     is released, and the cancelled request gets no response, as the protocol requires.
   - On EOF, `main()` waits up to 30 s for cleanup.
7. **stdio robustness.**
   - stdout carries only the protocol.
   - A request the SDK's JSON parser rejects (a lone-surrogate escape, an integer of more than 4300
     digits, a line that is not JSON) is answered with JSON-RPC error -32700 or -32600. The reply
     carries the request's id when it can be read, and `null` otherwise, instead of leaving the
     client waiting forever.
8. **Amendments to ADR 0013.**
   - **§2:** `specaudit audit` reports a path that does not exist as a CRITICAL `UNSUPPORTED_SPEC`
     finding, like any other load error. The exit code is 1 when something else loaded and 2 when
     nothing did. `specaudit diff` still rejects a missing file as a usage error (exit 2), because
     it compares exactly two files.
   - **§9:** in SARIF, load errors are results under the `UNSUPPORTED_SPEC` rule, their finding
     kind. There is no separate `SPEC_LOAD_ERROR` rule, so the rules are exactly the
     `FindingKind`s.
   - **§10:** the LLM install hint (`llm.generator.INSTALL_HINT`) no longer says
     `pip install 'specaudit[llm]'`, because the package is not on PyPI. It now says
     `uv sync --extra llm` (or `pip install -e '.[llm]'`) in a SpecAudit checkout.
   - **§12:** the example workflow installs only the core (`uv sync --no-dev`), which shows that
     the audit needs neither the test tools nor the `[llm]` extra.
9. **Documented deviations from SPECS.md** (each confirmed by the critic):
   - **`@spec_meta` takes keyword arguments only**, as ARCHITECTURE §4.3 binds. SPECS §4 shows a
     positional-or-keyword signature. `@spec_meta(True)` would hide which flag is meant; the
     adapter reports it as a CRITICAL `UNSUPPORTED_SPEC`.
   - **The SMT-LIB2 adapter reads SpecAudit's own convention only**: one `result` constant per
     function block, the sorts `Int`/`Real`/`Bool`/`String`/`(Seq T)`, and no uninterpreted
     functions, datatypes or `declare-sort`. SPECS §3 labels it "Dafny/Verus/Lean interop".
     Verification conditions from those tools need a translator into this convention, which has
     not been built.
10. **Smaller API decisions.**
    - `cluster_specs(specs, config=DEFAULT_CONFIG)`, so the SPECS call form `cluster_specs(specs)`
      works.
    - `Witness.not_returned` marks a reference or mutant call that raised or timed out. A `str`
      function that returns the text `"raises"` is no longer confused with one that raised.
    - All CLI output, including JSON, the version line, error lines and tracebacks, now goes
      through helpers in `reporting/terminal.py`, as CLAUDE.md requires. A test checks that
      `cli.py` writes nothing itself.

## Alternatives
- **Running tool calls concurrently.** Rejected: it would need per-thread Z3 contexts for every
  term SpecAudit builds, and per-call seeds. The lock is simple, and the tests show it is needed:
  the SDK does overlap calls when the lock is replaced by a no-op.
- **Ignoring cancellation.** Rejected: an abandoned call would keep the lock for minutes and stall
  every later call (review finding MCP-2).
- **Keeping `mcp>=1.2.0`.** Rejected: the server cannot be built on releases before 1.10, and a
  resolver could combine 1.10–1.20 with a pydantic the SDK cannot import.

## Consequences
- A coding agent can call SpecAudit in a loop and stop on a clear criterion. A misbehaving client
  (malformed JSON, a cancelled call, a disconnect) cannot hang the server or stall later calls.
- The strict-argument patch depends on MCP SDK internals and must be re-checked when the SDK is
  upgraded; the test suite does this.
- The mcp 1.x path is checked only by hand.
