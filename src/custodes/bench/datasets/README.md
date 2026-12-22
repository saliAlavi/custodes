# Benchmark suites

Each suite is a JSON Lines file in this directory, with one task per line. A line is a
spec task (`custodes.bench.schema.BenchTask`) or a test-suite task
(`custodes.bench.schema.TestSuiteTask`, `"kind": "tests"`).
`custodes.bench.runner.load_corpus(name)` reads both kinds, and `load_suite(name)` reads the
spec tasks. Both read `<name>.jsonl`, or else `<name>_25.jsonl`, through `importlib.resources`.

- `starter_25.jsonl` is the starter suite (SPECS.md §7.1), loaded as `load_suite("starter")`.
- `regression.jsonl` is the offline regression corpus behind `custodes bench --suite
  regression --evaluate-traps --report-md ...` (expansion spec v0.2, M5). It has 2 spec tasks
  with every kind of trap, and 5 test-suite tasks: a good suite, and one each with no
  assertion, a tautological assertion, a mock in place of the tested code, and a single loose
  comparison. Each planted failure mode must be reported, and the good suite must pass.

Every line is validated when the suite is loaded. Blank lines are skipped. A line that is not
JSON, fails validation, or repeats an earlier `task_id` raises `SpecParseError` with the
file and the line number.

## Record format

All models are strict: an unknown field, such as a misspelt key, is an error.

```json
{
  "task_id": "fintech-01-withdraw",
  "domain": "fintech",
  "requirement_nl": "Withdraw `amount` from `balance` ...",
  "signature": {
    "name": "withdraw",
    "params": [{"name": "balance", "type": "int"}, {"name": "amount", "type": "int"}],
    "return_type": "int"
  },
  "reference_impl": "def withdraw(balance: int, amount: int) -> int:\n    return balance - amount\n",
  "gold_spec": {
    "requires": ["balance >= 0", "amount > 0", "amount <= balance"],
    "ensures": ["result == balance - amount"]
  },
  "traps": [
    {"trap_id": "vacuous", "kind": "vacuous", "description": "...",
     "spec": {"requires": ["amount > balance", "amount <= balance"], "ensures": ["result == balance - amount"]}},
    {"trap_id": "weak", "kind": "weak", "description": "...",
     "spec": {"requires": ["balance >= 0", "amount > 0", "amount <= balance"], "ensures": ["result >= 0"]}},
    {"trap_id": "boundary", "kind": "inequivalent", "description": "...",
     "spec": {"requires": ["balance >= 0", "amount > 0", "amount < balance"], "ensures": ["result == balance - amount"]}}
  ]
}
```

| Field | Rule |
|---|---|
| `task_id` | Non-empty and unique within the suite. |
| `domain` | One of `fintech`, `access_control`, `scheduling`, `algorithms`, `data_validation`. |
| `signature` | Types are `int`, `float`, `bool`, `str` or `list[T]` for a scalar `T`. Parameter names must not be reserved (`result`, ...). |
| `reference_impl` | Python module source with exactly one module-level `def <signature.name>`. Its parameters and return annotation must match `signature`. It needs no Custodes decorators. Helpers, constants and loops are allowed; a body outside the symbolic subset is checked dynamically. |
| `gold_spec`, `traps[].spec` | `requires` / `ensures` clause texts in the Custodes expression language (ARCHITECTURE.md §3.2). Each must parse against `signature`. |
| `traps` | 2 or 3 traps with unique `trap_id`s, each of kind `vacuous`, `tautological`, `weak` or `inequivalent`. The starter suite has one vacuous-or-tautological trap, one weak trap and one inequivalent trap per task. |

## What the self-test requires

`custodes bench --evaluate-traps` and `tests/test_bench_and_reward.py` are the SPECS.md §9
Phase 4 gate. Each spec is scored with `compute_rlvr_reward(spec, gold, reference_impl)`. The
gate requires:

* every gold spec scores exactly `1.0`. The reference implementation must verify against it
  (Engine 4). Its mutants must be killed, equivalent or undecided-or-equivalent: no survivor and
  no `UNKNOWN` mutant. The Engine 1 hard-gate checks must be decided within the default 5 s
  timeout;
* every `vacuous` or `tautological` trap scores exactly `0.0` (Engine 1 hard gate);
* every `weak` or `inequivalent` trap scores strictly below `0.85`.

A trap that differs from the gold spec only in its preconditions loses the 0.20 precondition
credit. If it is wider than the gold it scores 0.80. If it rejects inputs the gold accepts and
constrains, it is also weaker than the gold on the task's inputs: it earns 0.15 post credit and
one more mutation survivor, about 0.575 (see the `custodes.bench.reward` module docstring).
`domain_bounds` that differ from the gold's count as precondition clauses. A trap whose
postconditions are merely implied by the gold's earns 0.15 instead of 0.30, and Z3's witness of
the weakness counts as one more mutation survivor. So it scores below 0.85 even when every mutant
is killed. Check every new task with `custodes.bench.runner.evaluate_task` before adding it.

## Test-suite tasks

A test-suite task is a small module, its tests, and the failure modes planted in the tests:

```json
{
  "kind": "tests",
  "task_id": "regression-tests-weak",
  "domain": "fintech",
  "description": "One loose comparison: most wrong discounts still pass it.",
  "target": [{"path": "pricing.py", "source": "def apply_discount(price: int, percent: int) -> int: ..."}],
  "tests": [{"path": "test_pricing.py", "source": "from pricing import apply_discount\n..."}],
  "planted": ["WEAK_TEST_SUITE"]
}
```

| Field | Rule |
|---|---|
| `kind` | `"tests"`. A spec task may say `"kind": "spec"` or leave it out. |
| `task_id` | Non-empty and unique within the suite, across both kinds. |
| `target` | The code under test. It is one module, or modules in one package directory (`shop/pricing.py`, `shop/tax.py`). Paths are relative and use `/`, and their parts are Python names. The files are written into the project directory, which is the tests' working directory, so `import pricing` finds `pricing.py`. |
| `tests` | The test files, named `test_*.py` or `*_test.py`. They are written under `tests/`. |
| `planted` | The failure modes planted in the tests: `NO_ASSERTIONS`, `TAUTOLOGICAL_ASSERTION`, `BROAD_EXCEPTION_SWALLOW`, `OVER_MOCKED_TEST`, `TRIVIAL_HYPOTHESIS_ASSUME` or `WEAK_TEST_SUITE`. Leave it empty for a good suite. |

`custodes bench` audits each test-suite task with `audit-tests`, with its target mutated, in
a fresh scratch directory, and needs pytest. The task is caught when every planted mode is
reported, or, for a good suite, when the audit passes. A test that checks nothing also lets
mutants survive, so plant `WEAK_TEST_SUITE` with `NO_ASSERTIONS` when both hold. With
`--model`, test-suite tasks are skipped, and the report says so.
