# ADR 0005: Dynamic modes execute user code in a resource-limited worker process

## Context
Dynamic mutation and verification must run the reference function and up to 50 mutants on 200
inputs each, with mutants that may loop forever or exhaust memory. SpecAudit code must not call
`eval`/`exec`.

## Decision
A single worker process per batch (`python -m specaudit.runtime.worker`) loads modules with
`runpy.run_path`, applies `RLIMIT_AS`/`RLIMIT_CPU`, a per-call `setitimer` timeout and an overall
wall-clock limit; on a crash the batch is retried one job per process. Engines depend on the
`FunctionExecutor` protocol, not on the subprocess implementation.

## Alternatives
One process per call (too slow: ~10 000 calls per function); in-process execution (an infinite loop
or a crash in a mutant would take down SpecAudit).

## Consequences
The sandbox limits resources but is not a security boundary against malicious code (no filesystem or
network isolation); this is stated in the README. Audit only code you would run in your own tests.
