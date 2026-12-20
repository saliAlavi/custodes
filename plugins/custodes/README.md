# Custodes plugin for Claude Code

This plugin connects Claude Code to [Custodes](https://github.com/saliAlavi/custodes), the verifier for
the verifier. Custodes uses the Z3 SMT solver and mutation testing to check that a specification
really constrains its code. It finds vacuous, tautological and weak `@requires`/`@ensures`
contracts. It proves two specs equivalent, or shows an input on which they disagree, and it checks
implementations against their contracts.

The plugin provides:

- **The Custodes MCP server.** Its tools are `audit_python_spec`, `diff_python_specs`,
  `verify_python_impl` and `score_spec_rlvr`. They run locally and need no API key.
- **The `audit-specs` skill** (`/custodes:audit-specs`). It tells Claude when to audit a spec,
  how to fix what the audit finds, and what not to do (for example, weaken a contract until it
  passes).

## Install

The MCP server starts with `uvx --from custodes==0.1.0 custodes mcp`, so you need
[uv](https://docs.astral.sh/uv/) on your `PATH`. The first start downloads Custodes from PyPI.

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
`withdraw(balance, amount)` with a contract and audit it with Custodes until it passes with an MKS
of 1.0."

## Platform and security

- Custodes is tested on Linux. Its sandbox uses POSIX resource limits, so the tools that run code
  (`audit_python_spec`, `verify_python_impl`, `score_spec_rlvr`) do not work on Windows. macOS is
  untested.
- Those tools execute the submitted module in a resource-limited worker process, which is **not a
  security boundary**: it has no filesystem or network isolation. Use them only on code you would
  run in your own tests. See the
  [security policy](https://github.com/saliAlavi/custodes/blob/main/SECURITY.md).

## Without the plugin

The server works with any MCP client. Install Custodes (`pip install custodes`) and register the
stdio command `custodes mcp`, for example
`claude mcp add --transport stdio custodes -- custodes mcp`.
[Chapter 6 of the manual](https://github.com/saliAlavi/custodes/blob/main/docs/MANUAL.md#6-custodes-with-ai-coding-agents)
shows the whole workflow with an agent (project instructions, a hook that audits every edit,
reviewing an agent's changes), and
[Reference 4.3](https://github.com/saliAlavi/custodes/blob/main/docs/REFERENCE.md#43-an-ai-coding-agent-loop-in-claude-code-mcp)
has every setup option.

License: [MIT + NO CLAUDE License 1.0](https://github.com/saliAlavi/custodes/blob/main/LICENSE)
(MITNC-1.0, SPDX identifier `LicenseRef-MITNC-1.0`), a source-available license.
