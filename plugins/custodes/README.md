# Custodes plugin for Claude Code

This plugin connects Claude Code to [Custodes](https://github.com/saliAlavi/custodes), which checks
that tests and specifications can catch bugs. For tests, it finds tests that cannot fail: no
assertion, an assertion that is always true, a swallowed error, a test of its own mocks. It also
runs the tests against small deliberate bugs in your code (mutants) to show which bugs they let
through. For `@requires`/`@ensures` contracts, it finds vacuous, tautological and weak ones. It
proves two contracts equivalent, or shows an input on which they disagree. It also checks
implementations against their contracts. It uses the Z3 SMT solver and mutation testing, offline.

The plugin provides:

- **The Custodes MCP server.** Its tools are `audit_tests`, `audit_python_spec`,
  `diff_python_specs`, `verify_python_impl` and `score_spec_rlvr`. They run locally and need no
  API key.
- **The `audit-tests` skill** (`/custodes:audit-tests`). It tells Claude to audit the tests it
  writes or changes before it says they are done. It also tells Claude to kill surviving mutants
  with tests whose expected values tell the bug apart, never with trivial assertions, and never
  to delete, skip or loosen a test.
- **The `audit-specs` skill** (`/custodes:audit-specs`). It tells Claude when to audit a spec,
  how to fix what the audit finds, and what not to do (for example, weaken a contract until it
  passes).

## Install

The MCP server starts with `uvx --from custodes==0.1.0 custodes mcp`, so you need
[uv](https://docs.astral.sh/uv/) on your `PATH`. The first start downloads Custodes from PyPI.

**Custodes is not on PyPI yet.** Until its first release is published, the plugin's server
cannot start, but the skills work. Add the server from GitHub instead:

```bash
claude mcp add --transport stdio --scope user custodes -- \
  uvx --from git+https://github.com/saliAlavi/custodes custodes mcp
```

In Claude Code:

```text
/plugin marketplace add saliAlavi/custodes
/plugin install custodes@custodes
```

Or from a shell:

```bash
claude plugin marketplace add saliAlavi/custodes
claude plugin install custodes@custodes
```

Run `/mcp` to check that the `custodes` server is connected. Then ask, for example: "Write
tests for `apply_discount` in `src/pricing.py`, and audit them with Custodes until they pass",
or "Write `withdraw(balance, amount)` with a contract and audit it with Custodes until it passes
with an MKS of 1.0."

## Platform and security

- The full test suite runs on Linux. On macOS and Windows, the tools that run code
  (`audit_tests`, `audit_python_spec`, `verify_python_impl`, `score_spec_rlvr`) use weaker
  sandbox modes (no memory limit; on Windows, no CPU-time limit either), and each result's
  `sandbox` section says what they do not protect against. CI runs the portable tests on both.
- Those tools execute code in resource-limited processes: `audit_tests` runs your project's
  tests with pytest, and the others run the submitted module. That is **not a security
  boundary**: there is no filesystem or network isolation. Use them only on code you would run
  in your own tests. See the
  [security policy](https://github.com/saliAlavi/custodes/blob/main/SECURITY.md).

## Without the plugin

The server works with any MCP client. Install Custodes (`pip install custodes`, or until it is on
PyPI `pip install git+https://github.com/saliAlavi/custodes`) and register the stdio command
`custodes mcp`, for example
`claude mcp add --transport stdio custodes -- custodes mcp`.
[Chapter 6 of the manual](https://github.com/saliAlavi/custodes/blob/main/docs/MANUAL.md#6-custodes-with-ai-coding-agents)
shows the whole workflow with an agent (project instructions, a hook that audits every edit,
reviewing an agent's changes), and
[Reference 4.3](https://github.com/saliAlavi/custodes/blob/main/docs/REFERENCE.md#43-an-ai-coding-agent-loop-in-claude-code-mcp)
has every setup option.

License: [Apache-2.0](https://github.com/saliAlavi/custodes/blob/main/LICENSE).
