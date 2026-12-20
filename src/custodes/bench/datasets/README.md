# Benchmark suites

Each suite is a JSON Lines file in this directory: one `BenchTask` record per line
(`custodes.bench.schema.BenchTask`). `custodes.bench.runner.load_suite(name)` reads
`<name>.jsonl`, or else `<name>_25.jsonl`, through `importlib.resources`. The starter suite
(SPECS.md §7.1) is `starter_25.jsonl`, loaded as `load_suite("starter")`.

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
