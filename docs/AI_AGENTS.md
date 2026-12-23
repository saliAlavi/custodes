# Custodes with AI coding agents

**The situation.** You ask an agent for a function "with tests". It reports that everything passes.
That is true, and it may mean little: an agent stops when its checks pass, and a check that says
less is easier to pass.

Custodes changes the goal from "make the tests pass" to "make the tests pass *and* catch bugs".
Set it up once, and the agent checks its own work before it says that it is done.

- [Set it up](#set-it-up): five minutes, for Claude Code or any other agent.
- [What to ask](#what-to-ask)
- [Review what the agent did](#review-what-the-agent-did)
- [Did the agent change the rule?](#did-the-agent-change-the-rule)
- [When something goes wrong](#when-something-goes-wrong)

If you are new to Custodes, read [the idea in one minute](MANUAL.md#1-the-idea-in-one-minute) first.

## Set it up

### 1. Install Custodes in your project

```bash
pip install custodes      # in the project's virtual environment
```

Start the agent from a shell where that environment is active, so that it finds the command.

### 2. Tell the agent the rules

Put this in `CLAUDE.md` (Claude Code) or `AGENTS.md` (many other agents). If you do not use
contracts, the first half is enough:

<!-- file: docs/examples/agent/project_instructions.md -->
```markdown
## Tests (Custodes)

- After you write or change tests, run
  `custodes audit-tests <test files> --target <the code they test>`. Fix what the Verdict lists,
  and repeat until it passes.
- To catch a surviving mutant, add a test on an input where the original and the mutant give
  different results. Take the expected value from the requirement, not from running the code.
- Never add an assertion that holds whatever the code does (`is not None`, `isinstance`, a loose
  bound). Never delete, skip or loosen a test, or mock the code under test, to make the audit
  pass. If a mutant cannot be caught, tell me why.

## Contracts (Custodes)

- Write `@requires` and `@ensures` from the requirement or the docstring, not from the code.
- Then run `custodes audit --min-mks 1.0 <file>`. Fix CRITICAL findings first, then a
  counterexample, then surviving mutants, and repeat until it passes.
- When there is a counterexample, decide from the requirement whether the code or the contract is
  wrong. If the requirement does not say, ask me and show me the counterexample.
- Never delete or weaken a clause, or narrow the inputs (`@requires`, `domain_bounds`,
  `nondeterministic=True`), only to make the audit pass.
- If you change a contract that already existed, tell me, and show me what `custodes diff`
  reports between the old version (`git show HEAD:<file>`) and the new one.
- `UNKNOWN` is not a pass, and `VERIFIED_BOUNDED` means tested, not proved. Tell me which result
  you got.
```

That is all you need. The next two steps are optional.

### 3. Optional: check contracts after every edit

Rules are requests, and on a long task an agent can forget them. A *hook* is a command that Claude
Code runs by itself after each edit. This one audits the contracts in each file that Claude changes,
and shows Claude the report when the audit fails.

Copy [`audit_contracts.py`](examples/agent/hook/audit_contracts.py) to
`.claude/hooks/audit_contracts.py`, and add this to `.claude/settings.json`:

<!-- file: docs/examples/agent/hook/settings.json -->
```json
{
  "hooks": {
    "PostToolUse": [
      {
        "matcher": "Edit|Write",
        "hooks": [
          {
            "type": "command",
            "command": "\"$CLAUDE_PROJECT_DIR\"/.venv/bin/python \"$CLAUDE_PROJECT_DIR\"/.claude/hooks/audit_contracts.py",
            "timeout": 300
          }
        ]
      }
    ]
  }
}
```

You can try it without an agent. This sends the hook the same kind of message that Claude Code sends
after an edit:

<!-- cwd: docs/examples/agent -->
```console
$ python hook/audit_contracts.py < hook/edit_first_try.json
Custodes: the contracts in 1_first_try/withdraw.py fail the audit. Fix what the Verdict lists.
Do not delete or weaken a clause, or narrow the inputs, to make the audit pass.
If a clause looks wrong, say so.
...
Verdict: FAILED
    - `withdraw`: mutation kill score 0.62 is below the minimum 0.85
$ echo $?
2
```

Exit code 2 tells Claude Code to show the report to Claude. When the audit passes, the hook prints
nothing. A hook runs with your permissions, so read it before you add it.

The hook checks contracts only. Test audits take longer, so leave them to the rules above and to
[CI](MANUAL.md#3-check-every-pull-request).

### 4. Optional: the Claude Code plugin

The plugin adds two skills, which tell Claude when and how to audit, and an MCP server, which lets
Claude call Custodes as a tool. It needs [uv](https://docs.astral.sh/uv/):

```text
/plugin marketplace add saliAlavi/custodes
/plugin install custodes@custodes
```

Type `/mcp` to check that `custodes` is connected. The plugin has been installed from a local copy
of the repository. Installing it from GitHub, and using it in a real session, have not been tested
yet. If it gives you trouble, steps 1 and 2 work without it.

**Other agents and editors.** Any tool that can start a local MCP server can use the command
`custodes mcp`; [`mcp.json`](examples/agent/mcp.json) has the usual entry. The five tools are
described in [reference 4.3](REFERENCE.md#43-an-ai-coding-agent-loop-in-claude-code-mcp).

## What to ask

| You want | Ask |
|---|---|
| Better tests for existing code | "Audit the tests of `src/pricing.py` with Custodes. Add tests until every mutant is caught, or tell me why one cannot be." |
| Tests for new code | "Write tests for `apply_discount` from its docstring, then audit them until they pass." |
| A rule checked for every input | "Write `shipping(total)` with a Custodes contract from this requirement: ... Audit it until it passes." |
| Bugs in old code | "Add contracts to the functions in `billing/`, written from their docstrings. Show me every counterexample before you change any code." |

**For the functions that matter most, approve the rule first.** Then the agent cannot fit the rule
to its code:

1. "Write only the contract for `withdraw` from this requirement: ... Leave the body empty." Read the
   few lines, correct them and commit them.
2. "Implement `withdraw` so that `custodes audit withdraw.py` passes. Do not change the `@requires`
   or `@ensures` lines."

## Review what the agent did

**Tests.** Run the audit on what the branch changed:

```bash
custodes audit-tests tests --target src --base origin/main
```

If it passes, the tests catch at least 85% of the planted bugs. Then read the expected values, and
ask whether they come from the requirement or from the code.

**Contracts.** Audit the whole change at once. Here an agent wrote three checkout functions:

<!-- cwd: docs/examples/pull_request -->
```console
$ custodes audit checkout
...
Verdict: FAILED
    - IMPL_VIOLATION in `can_refund`: `can_refund` violates postcondition
      `result == (is_owner or role == ADMIN)` (line 7) on the valid input
      role=0, is_owner=True: it returns False.
    - `can_refund`: the implementation is not verified (violated)
    - `can_refund`: mutation kill score 0.00 is below the minimum 0.85
    - `order_total`: mutation kill score 0.16 is below the minimum 0.85
```

- `can_refund` is **wrong**: the owner of an order cannot refund it. The code says `and` where the
  rule says `or`. Fix this first.
- `order_total` has a **contract that says too little**. Ask for the exact rule.
- `loyalty_points`, the third function, is not in the list. It passed every check, **and it still has
  a bug**:

<!-- excerpt: docs/examples/pull_request/checkout/points.py -->
```python
@requires("total >= 0")
@ensures("implies(total > 10000, result == total // 100 * 2)")
@ensures("implies(total <= 10000, result == total // 100)")
def loyalty_points(total: int) -> int:
    """One point per full 1.00 spent. Orders of 100.00 or more earn double points."""
```

The docstring says "100.00 *or more*", and the contract says `>`. The agent copied the contract from
its code, mistake included. Custodes can tell you that a rule is strong and that the code keeps it,
but only you can tell whether it is the *right* rule. So read the contracts. They are the shortest
part of the change.

## Did the agent change the rule?

**The situation.** The audit says that the code breaks the rule. The honest fix is in the code. The
easy fix is to change the rule. Here the rule was "orders of 50.00 or more ship free", and the agent
made it match the wrong code:

<!-- excerpt: docs/examples/agent/gaming/bent_contract.py -->
```python
@ensures("implies(total > 5000, result == 0)")
@ensures("implies(total <= 5000, result == 499)")
```

The audit now passes, because the new rule and the code agree. To notice, compare the contract with
the one that you approved:

<!-- cwd: docs/examples/agent/gaming -->
```console
$ custodes audit bent_contract.py
...
Verdict: PASSED
$ custodes diff approved.py bent_contract.py
...
    input: total=5000
    output: result=0
    spec A (`shipping`): ALLOWS
    spec B (`shipping`): FORBIDS
...
```

In a real project, take the approved version from the main branch:

```bash
git show origin/main:src/shipping.py > /tmp/approved.py
custodes diff /tmp/approved.py src/shipping.py
```

A changed rule is not always wrong, because requirements change. But a person should decide that.

Look for these shortcuts too:

- a new `@requires` line that leaves out the input that failed
  ([example](examples/agent/gaming/excluded_input.py));
- a contract or a test that was deleted, because what is not there is not audited;
- a lower `--min-mks`, an added `# custodes: ignore[...]` or a removed CI step.

## When something goes wrong

| You see | What to do |
|---|---|
| The agent gets `custodes: command not found` | Start it from a shell where the project's environment is active, or write `.venv/bin/custodes` in the rules. |
| Claude Code asks for permission every time | Allow the commands in `.claude/settings.json`: `"permissions": {"allow": ["Bash(custodes audit *)", "Bash(custodes audit-tests *)", "Bash(custodes diff *)"]}`. |
| `/mcp` shows `custodes` as failed | The plugin needs `uv` on the `PATH`, and network access the first time it starts. |
| The hook never runs | Check that `/hooks` lists it, and that the Python path in `settings.json` exists. |
| The hook says `custodes is not installed` | Install Custodes in the Python that `settings.json` names. |
| An MCP tool cannot import your modules | The contract tools check one module on its own. For files in a project, let the agent run `custodes audit <file>` instead. |

Custodes runs the code that it audits, with your permissions. Let an agent audit only code that you
would run yourself.
