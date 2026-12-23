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
