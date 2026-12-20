## Contracts (Custodes)

- When you write or change a function that has a Custodes contract (`@requires` and
  `@ensures`), or I ask for one, write the postconditions from the requirement or the
  docstring, not from the code.
- Then audit the file with `custodes audit --min-mks 1.0 <file>` and fix what the Verdict
  lists, in this order: CRITICAL findings, then a counterexample, then surviving mutants.
  Repeat until the audit passes. If a mutant cannot be killed, tell me why.
- For files in this project, use that command, not the Custodes MCP tools: the tools cannot
  import our other modules. `verify_python_impl` alone is never a pass, because it does not
  check the contract.
- When the audit finds a counterexample, decide from the requirement whether the code or the
  contract is wrong. If the requirement does not say, ask me and show me the counterexample.
- Never delete or weaken a clause, add a `@requires`, or add `domain_bounds` or
  `nondeterministic=True` only to make the audit pass. If you think a clause is wrong, say so.
- When you change a contract that already existed, tell me, and show me what `custodes diff`
  reports between the old version (`git show HEAD:<file>`) and the new one.
- `UNKNOWN` is not a pass, and `VERIFIED_BOUNDED` means tested, not proved. Tell me which
  result you got.
