---
name: audit-specs
description: Checks that a formal specification really constrains its code, using the Custodes verifier (Z3 SMT solver, mutation testing, equivalence checking). Use when writing or reviewing Python functions with Custodes contracts (@requires/@ensures from the custodes package) or SMT-LIB2 specs in Custodes' convention; when asked whether such a spec is vacuous, tautological, too weak, or equivalent to another version of it; when a spec "verifies" but might accept wrong code; or when scoring candidate specs against a gold spec for RLVR.
---

# Audit specifications with Custodes

A specification can verify and still say nothing. Custodes, "the verifier for the verifier", answers
three questions about a spec:

1. **Does it mean anything?** It finds contradictory preconditions (`VACUOUS_PRECONDITION`),
   contradictory postconditions (`UNSATISFIABLE_SPEC`) and postconditions that hold for any result
   (`TAUTOLOGICAL_POSTCONDITION`).
2. **Is it strong enough?** It mutates the implementation and counts how many behaviourally different
   mutants the contract rejects: the mutation kill score (MKS). A surviving mutant is a wrong
   implementation the contract accepts, with a concrete witness input.
3. **Do two versions agree?** It proves two specs equivalent, or gives an input and output where
   they disagree.

It also checks the implementation against the contract: a Z3 proof for loop-free code, bounded
testing otherwise. Everything runs locally and deterministically. No API key is needed.

## Tools

This plugin starts the Custodes MCP server. Its tools appear as
`mcp__plugin_custodes_custodes__<tool>`:

| Tool | Use it to |
|---|---|
| `audit_python_spec` | Run the full audit of a module (contract checks, implementation check, mutation analysis). Gives `passed`, `failure_reasons` and `next_steps`. |
| `diff_python_specs` | Check whether two contracts of the same function are equivalent. Nothing is executed. |
| `verify_python_impl` | Check only the implementation against its contract. It does not detect a vacuous contract. |
| `score_spec_rlvr` | Score a candidate contract against a gold contract (reward in [0, 1]). |
| `audit_tests` | Check that a test suite can catch bugs (the `audit-tests` skill says how). |

The description of every contract tool ends with the contract syntax. The server needs `uv` on `PATH`, because it
runs `uvx --from custodes==<version> custodes mcp`. If the tools are missing, run the CLI instead,
which takes files:

```bash
custodes audit path/to/module.py --format json    # or: uvx --from custodes==0.2.0 custodes audit ...
custodes diff old_spec.py new_spec.py             # exit 0 only when proved equivalent
custodes audit specs/ --min-mks 1.0               # directories are searched recursively
custodes audit spec.smt2 --timeout-ms 20000       # SMT-LIB2 files, and a longer Z3 time limit
```

The exit codes are 0 for passed, 1 for a failed gate, and 2 for a usage or internal error or when
nothing could be loaded. A load error next to code that loads is a CRITICAL finding (exit 1).
Exit 1 does not mean "there are findings": `REDUNDANT_CLAUSE`, `UNDERSPECIFIED_OUTPUT` and
`PARTIAL_CLAUSE` alone exit 0, but `WEAK_SPEC` and `IMPL_UNVERIFIED` fail the gate.

## Workflow: write a function and its contract

1. Write a typed, module-level function and its contract:

   ```python
   from custodes import ensures, requires

   @requires("balance >= 0")
   @requires("amount > 0")
   @ensures("implies(amount <= balance, result == balance - amount)")
   @ensures("implies(amount > balance, result == balance)")
   def withdraw(balance: int, amount: int) -> int:
       return balance - amount if amount <= balance else balance
   ```

2. Call `audit_python_spec` with the whole module as `source_code`. Use `min_mks=1.0` when you own
   the contract. The default 0.85 is the CI threshold. For a file of the user's project that
   imports the project's other modules, run `custodes audit --min-mks 1.0 <file>` instead: the
   MCP tools run the module in a scratch directory, where those imports fail.
3. Fix things in the order of `next_steps`:
   - load errors and CRITICAL findings first: a vacuous, unsatisfiable or tautological contract
     checks nothing;
   - then an implementation counterexample: fix the code, or the contract if it states the wrong
     behaviour. Then audit again before you touch the surviving mutants: while the implementation
     violates the contract, a surviving mutant may be the correct behaviour (its step says so),
     and a postcondition that rejects it would bless the bug;
   - then each surviving mutant: add or tighten a postcondition that rejects the mutant's output
     on its witness input, without rejecting the reference output;
   - then the remaining warnings (`UNDERSPECIFIED_OUTPUT`, `PARTIAL_CLAUSE`).
4. Audit again. Repeat until `passed` is true and `next_steps` is empty.

## Rules

- **Never weaken a contract to make it pass.** Removing the clause that fails, or loosening it to
  match buggy code, defeats the purpose. So does narrowing the inputs: do not add a `@requires` or
  `domain_bounds` to exclude a counterexample or a witness unless the requirement excludes those
  inputs. If the implementation violates the contract, decide which one is wrong from the
  requirement. If the requirement does not say, ask the user and show the witness.
- **`UNKNOWN` is not a pass.** A Z3 timeout or an unclassified mutant is undecided. Simplify the
  clause, or re-run with the CLI and a larger `--timeout-ms` (the MCP tools use a fixed 5 s per
  query). Do not report it as verified.
- **`VERIFIED_BOUNDED` is evidence, not a proof.** It means sampled inputs passed. Say "tested on N
  sampled inputs" rather than "proved". Loops and calls to non-builtin functions give bounded
  results (`SYMBOLIC_FALLBACK`).
- **A surviving mutant with a reasonable output may mean the requirement is ambiguous.** Ask, rather
  than guess which behaviour is intended.
- **When two specs disagree** (`diff_python_specs`), turn the witness into a yes/no question for the
  user: "For balance=0, amount=1, should the result be 0 or may it be 1?"
- **The audit runs the code.** Engines 2 and 4, and so `audit_python_spec`, `verify_python_impl` and
  `score_spec_rlvr`, execute the module in a resource-limited worker process. That process is not a
  security boundary. Only submit code you would run in your own tests. The MCP tools run the module
  in a scratch directory, so it must be self-contained: the standard library and `custodes` can be
  imported, the project's other modules cannot. The CLI puts the audited file's own directory on
  `sys.path`, so local imports work there.

## What Custodes reads

- Contracts go on typed module-level functions: plain positional parameters with annotations, and an
  annotated return type. A contract on a method, a nested function, or a function inside an `if`,
  `try`, `with`, `for` or `while` block is a CRITICAL `UNSUPPORTED_SPEC`, so it fails the gate
  rather than being skipped.
- The types are `int` (unbounded), `float` (analysed as exact reals: `FLOAT_ABSTRACTION`), `bool`,
  `str`, and `list[T]` of those.
- Clauses are Python expressions. They can use `implies`, `iff`, `xor`, `a if c else b`, `abs`,
  `min`, `max`, `len`, indexing, and bounded `forall("i", lo, hi, body)` / `exists(...)` over
  `lo <= i < hi`. Slices, comprehensions, `None` and calls such as `sorted(xs)` are rejected with
  an error naming the construct.
- A clause that would raise (division by zero, an index out of range) counts as false. Guard it with
  `implies(len(xs) > 0, xs[0] > 0)`.
- `@spec_meta(nondeterministic=True)` says that several results for one input are intended (it
  skips the `UNDERSPECIFIED_OUTPUT` check). `@spec_meta(domain_bounds={"n": (0, 100)})` limits
  `int` parameters to inclusive ranges. Every check then covers only those inputs: code that runs
  only outside them is never checked. Take bounds from the requirement, and report a result with
  them ("verified for 0 <= n <= 100").
- SMT-LIB2 files (`.smt2`) are audited with the CLI (the MCP tools take Python source), in
  Custodes' convention: the return value is `(declare-const result <sort>)`, an assertion named
  `pre_…` is a precondition and one named `post_…` a postcondition. See the manual.
- Contracts written with icontract (`@icontract.require`/`ensure`) or deal (`@deal.pre`/`post`/
  `ensure`) are read when you ask: `custodes audit --libraries icontract,deal`, or
  `libraries` in `audit_python_spec`. Other contract systems (Dafny, JML) are not read.

## More

- [findings.md](findings.md): every finding kind, what it means and what to do about it.
- The user manual, with an example of each feature:
  <https://github.com/saliAlavi/custodes/blob/main/docs/MANUAL.md>
- The reference, with every option, finding kind, rule and limit:
  <https://github.com/saliAlavi/custodes/blob/main/docs/REFERENCE.md>
