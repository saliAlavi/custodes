# ADR 0001: Follow the SPECS.md layout, map it onto layers, add five supporting modules

## Context
SPECS.md fixes the package layout (`ir/`, `engines/`, `adapters/`, `bench/`, `reporting/`, `llm/`,
`cli.py`, `mcp_server.py`). The engineering guidelines ask for inward-pointing layers, ports for
I/O, one composition root and one responsibility per module.

## Decision
Keep the SPECS.md layout and file names. Map them onto layers as described in ARCHITECTURE.md §1.
Add these modules, each with one responsibility SPECS.md implies but does not name:

* `errors.py`, `config.py` – one exception hierarchy and one validated config object.
* `solver.py` – the only place Z3 solvers are created (seed + timeout + three-valued status).
* `ir/evaluator.py` – concrete evaluation (runtime checks and dynamic modes need it; `eval` is banned).
* `engines/sampling.py`, `engines/mutants.py` – input generation (shared by Engines 2 and 4) and
  mutant generation (split from the mutation auditor so each module has one reason to change).
* `runtime/` – the `FunctionExecutor` port and the subprocess sandbox adapter.
* `api.py` – application use cases shared by the CLI and the MCP server.

`reporting/models.py` (listed for Phase 5 in SPECS.md) is written first, because every engine
returns its models.

## Alternatives
A `domain/application/infrastructure/` directory layout: rejected because SPECS.md prescribes the
layout and the layer mapping can be kept by import rules instead of directories.

## Consequences
Engines never construct an executor; tests and `api.py` do. The ban on `eval`/`exec` is enforced by
ruff (`S102`, `S307`) and by a test that scans the source tree.
