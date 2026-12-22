# ADR 0026: Reading icontract and deal contracts

## Context
Teams that already write Python contracts mostly use icontract
(`@icontract.require(lambda x: x > 0)`) or deal (`@deal.pre(lambda x: x > 0)`). To audit such
code, they would have to rewrite every decorator as `@requires("x > 0")`. Milestone 4 of the
v0.2 expansion spec asks for opt-in adapters:
- they read those decorators, with no runtime dependency on either library;
- they translate pure lambdas through the existing clause parser;
- they give an explicit diagnostic, never a silently dropped clause, for anything else;
- `@requires`/`@ensures` stay unchanged.

The two libraries call a condition differently. We checked this against icontract 2.7.3 and
deal 4.24.6:
- **icontract** passes the arguments by name, so a condition may take any subset of the
  parameters. `result` is the return value, and `OLD` holds snapshot values.
- **deal**'s `pre` and `ensure` pass the call's arguments *as given*:
  - by position for a positional call, by name for a keyword call;
  - so `@deal.pre(lambda b, a: ...)` on `def f(a, b)` means different things for `f(1, 2)` and
    `f(a=1, b=2)`;
  - `ensure` adds `result=` as a keyword;
  - the short form `lambda _: _.x` reads the arguments by name.
- **deal**'s `post` passes only the result. There, the short form `_` holds the *arguments*,
  not the result.

## Decision
1. **Opt-in.** `AuditConfig.contract_libraries` (`--libraries deal,icontract` on `audit` and
   `diff`) lists the libraries whose decorators are read. Without it nothing changes, with two
   exceptions, both of which replace a silent gap:
   - **A function whose only contracts are a library's** is skipped as before. It is now also
     counted in `AuditReport.unread_contracts`, and the terminal report and stderr say how many
     functions were not audited and which option reads them.
   - **A function with Custodes clauses and an unread library contract** is a load error.
     Auditing the Custodes clauses alone would report a partial contract as complete.
2. **Name resolution** (`ModuleScope.libraries`, with the rules ADR 0017 set for Custodes' own
   decorators):
   - `import deal`, `import icontract as ic`;
   - `from deal import pre as p`, `from deal import *`;
   - a module-level decorator variable `positive = deal.pre(...)`, used as `@positive`.

   A name the module also binds in another way is unresolved, which is an error when its
   library is enabled. Nothing is imported.
3. **Translation** (`adapters/library_contracts.py`). The lambda's body becomes clause text for
   the existing parser, after renaming:
   - icontract: parameters must be the function's parameters, or `result` in `ensure`;
   - `deal.pre`: exactly the function's parameters, in order, or `_`;
   - `deal.post`: one parameter (renamed `result`), not `_`;
   - `deal.ensure`: the function's parameters, then `result`, or `_`;
   - `_.name` → `name`, and `deal.implies(a, b)` → `implies(a, b)`.

   Refused:
   - a free name that is a parameter of the function but not of the lambda, which at run
     time is a global;
   - `result` taken from outside the lambda;
   - Custodes' clause helpers (`forall`, `implies`, ...) unless they are deal's `implies`;
   - a builtin that the module rebinds;
   - lambda defaults and `*args`;
   - nested lambdas, comprehensions and `:=`.

   Other arguments (`description`, `enabled`, `error`, `message`, `exception`) are ignored. A
   contract with `enabled=False` is still the function's stated contract and is read.
4. **What is not read** stops the function with a CRITICAL `UNSUPPORTED_SPEC` finding that
   names the decorator and the reason. That covers:
   - conditions that are not lambdas;
   - `OLD` and `icontract.snapshot`;
   - `deal.raises` and `deal.reason` (Custodes does not model the exceptions a contract
     allows);
   - `deal.chain`, `deal.inherit`, `deal.dispatch`;
   - invariants;
   - any other member used as a decorator.

   We use the existing `UNSUPPORTED_SPEC` kind, not a new `UNSUPPORTED_CONTRACT`: it already
   means "a contract Custodes cannot read", and its SARIF rule and documentation carry over. A
   function is never audited with part of its contract.
5. **Markers.** `deal.has`, `deal.pure`, `deal.safe` and `deal.example` say nothing about values.
   They are accepted and add no clause, and, like `@spec_meta`, they do not make a function
   contracted on their own. `safe` (never raises) is what Custodes requires of every function
   anyway.
6. **Engines.** `Implementation.contract_libraries` records whose decorators were read. For
   those, the symbolic translator treats the decorators as transparent. On a valid input the
   wrapper returns the body's value, or raises when the body breaks the contract, which
   Engines 2 and 4 already count as breaking it (a violation, a killed mutant). Code that
   runs (dynamic mode) runs with the library's wrapper, so the library must be installed
   where Custodes runs. Reading the contracts does not need it.
7. **Contracts outside module-level functions** (methods, nested functions, calls such as
   `deal.pre(...)(g)`) are reported as for Custodes' own decorators when the library is
   enabled.

## Alternatives
- **Read the libraries by default.** That would change what existing runs audit, and the spec
  asks for opt-in. The unread-contracts note gives the discoverability that a default would.
- **Import the module and read the conditions from the library's objects.** That would run the
  user's module and need the library installed, against the static-reading rule (SPECS.md
  §2.1).
- **Audit the clauses that can be read and report the rest.** A dropped precondition makes the
  checks report violations on inputs the real contract excludes, and a dropped postcondition
  makes the contract look weak. Either is a misleading finding.
- **A new finding kind `UNSUPPORTED_CONTRACT`.** That would split one condition across two rule
  ids for every consumer (SARIF, the plugin's tables).

## Consequences
- An icontract or deal code base is audited with `--libraries icontract` or `--libraries deal`,
  without rewriting its decorators.
- `tests/test_library_contracts.py` checks the reading against the real libraries (dev
  dependencies, not runtime ones) on input grids, for both calling styles of deal.
- Code that uses `OLD`, `deal.raises` or `deal.chain` is not audited until those are modelled.
  The error says so for each function.
