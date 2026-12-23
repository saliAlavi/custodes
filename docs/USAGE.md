# Custodes usage notes

Longer material that the [README](../README.md) only points to. Run the commands from the root
of your checkout; with a pip installation, leave out the `uv run` prefix. Every snippet here was
run, and the outputs shown are real.

- [Runtime contract checks](#runtime-contract-checks)
- [Python API](#python-api)
- [Scoring candidates for a benchmark task](#scoring-candidates-for-a-benchmark-task)
- [LLM candidates and custom suites](#llm-candidates-and-custom-suites)

## Runtime contract checks

At run time the decorators cost nothing. They return the original function with the contract
attached as metadata (`custodes.contracts.get_contracts(fn)`). If `CUSTODES_RUNTIME_CHECK=1`
(or `true`, `yes`, `on`) is set when the module is imported, each call is checked:

1. the preconditions;
2. the call itself;
3. the postconditions, with the clauses evaluated under Python semantics.

A failed clause raises `ContractViolation`, which names the clause:

```bash
cat > runtime_check.py <<'EOF'
from custodes import ensures, requires


@requires("amount > 0")
@ensures("result >= 0")
def withdraw(balance: int, amount: int) -> int:
    return balance - amount


print(withdraw(10, 3))
withdraw(1, 5)
EOF
CUSTODES_RUNTIME_CHECK=1 uv run python runtime_check.py
```

```console
7
Traceback (most recent call last):
...
custodes.contracts.ContractViolation: postcondition `result >= 0` of `withdraw` violated (balance=1, amount=5, result=-4)
```

Without the variable, the same script prints `7` and exits normally. The sandbox that runs
implementations during an audit sets `CUSTODES_RUNTIME_CHECK=0`.

## Python API

The CLI, the MCP server and the benchmark all go through `custodes.api`:

```python
from pathlib import Path

from custodes.api import audit_paths, diff_sources
from custodes.config import AuditConfig

report = audit_paths([Path("examples/weak_withdraw.py")], config=AuditConfig(timeout_ms=5000))
print(report.passed, report.failure_reasons)
for finding in report.all_findings:
    print(finding.severity.value, finding.kind.value, finding.function)

a = '''
from custodes import ensures, requires

@requires("x >= 0")
@ensures("result == x * 2")
def f(x: int) -> int:
    return x * 2
'''
print(diff_sources(a, a.replace("x * 2", "x + x")).status.value)
```

```text
False ['`withdraw`: mutation kill score 0.12 is below the minimum 0.85']
warning UNDERSPECIFIED_OUTPUT withdraw
warning WEAK_SPEC withdraw
equivalent
```

The other entry points are `audit_source`, `diff_paths`, `verify_source`, `score_sources` and
`disambiguate`. `AuditConfig` is a frozen, validated model that holds every engine parameter:

| Parameter | Default | Meaning |
|---|---|---|
| `timeout_ms` | 5000 | Per-query Z3 timeout (1 to 2³²−1). |
| `random_seed` | 42 | Seed for Z3 and the input samplers (0 to 2³²−1). |
| `max_mutants` | 50 | Mutants evaluated per function. `0` evaluates none: the mutation report has `evaluated=0` and no MKS, so the MKS cannot fail the gate (library only; the CLI requires at least 1). |
| `dynamic_samples` | 200 | Valid inputs sampled in dynamic mode. The cross-check of a proof runs at most 50 of them. |
| `min_mks` | 0.85 | Mutation kill score the gate requires. |
| `exec_timeout_s` | 2.0 | Wall-clock limit of one sandboxed call, in seconds: finite, above 0, at most 31,536,000 (`config.MAX_EXEC_TIMEOUT_S`, one year). |
| `exec_total_timeout_s` | 120.0 | Wall-clock limit of one sandbox worker, in seconds; same range. |
| `exec_memory_mb` | 2048 | Address-space limit (`RLIMIT_AS`) of the worker, in MiB: 64 to 2⁴³−1 (`config.MIN_EXEC_MEMORY_MB`, `config.MAX_EXEC_MEMORY_MB`). The bare worker already maps about 250 MB under a locale such as `en_US.UTF-8` (glibc maps its locale archive), about 35 MB under `LANG=C`. |
| `default_int_bound` | 1000 | Magnitude used to *sample* integers without `domain_bounds`; it does not restrict Z3 queries. |
| `quantifier_bound` | 8 | Range limit of the bounded-quantifier retry (at most 64). |
| `minimize_witnesses` | `True` | Ask Z3 for small witnesses. |
| `replay_witnesses` | `True` | Re-run symbolic witnesses concretely to cross-check them. |

A value out of range raises `pydantic.ValidationError`. `model_copy(update=...)` does not
validate; with such a copy the sandbox refuses to start ("cannot start the sandbox worker: ..."
names the bad value). A function that must run in the sandbox is then `UNKNOWN`
(`IMPL_UNVERIFIED`), which fails the gate; a proof stays `VERIFIED_PROVEN`, with a
`PROOF_UNCHECKED` note.

The architecture and the exact semantics are in [`ARCHITECTURE.md`](ARCHITECTURE.md).

## Scoring candidates for a benchmark task

`score_candidates` scores spec texts against a task of a suite with the RLVR reward. A candidate
that does not parse scores 0.0 with `SPEC_PARSE_ERROR`:

```python
from custodes.bench.runner import load_suite, score_candidates
from custodes.bench.schema import SpecSource

task = load_suite("starter")[0]
weak = SpecSource(requires=list(task.gold_spec.requires), ensures=["result >= 0"])
print([r.total_reward for r in score_candidates(task, [task.gold_spec, weak])])
# [1.0, 0.28823529411764703]
```

The first task is `fintech-01-overdraft-withdrawal`. Its gold spec scores exactly 1.0, and the
weak candidate scores 0.288.

## LLM candidates and custom suites

`custodes bench --model NAME [--samples N]` needs the `[llm]` extra and credentials (see
[reference 4.5](REFERENCE.md#45-disambiguate-an-english-requirement-with-an-llm)). For each task it generates `N` candidate specs (default 5) with the
model. It then scores them and reports the mean reward per task and per domain. A task whose
generation fails gets an error and a mean of 0.0. In that case the command exits 2 after printing
the report, because the means are then not a valid measurement. LLM sampling is not
deterministic; the scoring is.

A suite is a JSON Lines file with one task per line. `--suite NAME` loads
`src/custodes/bench/datasets/NAME.jsonl` (or `NAME_25.jsonl`). `--suite path/to/file.jsonl`
loads any file. The record format and the rules the self-test enforces are in
[`src/custodes/bench/datasets/README.md`](../src/custodes/bench/datasets/README.md).
