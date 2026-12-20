# ADR 0003: `@invariant` on a function is a postcondition

## Context
SPECS.md lists `@invariant` among the decorators but defines no semantics. SpecAudit analyses pure
functions, which have no loop or object state for an invariant to range over.

## Decision
`@invariant(expr)` adds a postcondition clause with `ClauseKind.INVARIANT` (may reference `result`).
All engines treat it exactly like `@ensures`; reports label it as an invariant.

## Alternatives
Class invariants or loop invariants: out of scope (SpecAudit audits module-level functions).

## Consequences
An invariant duplicated as an `@ensures` clause is flagged `REDUNDANT_CLAUSE`, as it should be.
