# Examples

Small files that you can run, listed by situation. Get them, then run a command from the table
inside the folder that it names:

```bash
git clone https://github.com/saliAlavi/custodes.git
pip install custodes pytest
cd custodes/docs/examples/test_audit/1_agent_tests
custodes audit-tests test_pricing.py
```

A test runs every command in these tables, and checks that the output contains the text in the last
column. New here? Do the first table from top to bottom. It takes five minutes.

## Do my tests catch bugs?

The same function, with tests that get better.

| Situation | Folder | Run | Look for |
|---|---|---|---|
| An agent wrote three tests. Two of them can never fail. | [test_audit/1_agent_tests](test_audit/1_agent_tests) | `custodes audit-tests test_pricing.py` | `NO_ASSERTIONS` |
| The tests look good now, but they miss 6 of 23 planted bugs. | [test_audit/2_real_asserts](test_audit/2_real_asserts) | `custodes audit-tests test_pricing.py --target pricing.py` | `17 killed, 6 survived` |
| Four more inputs, and every bug is caught. | [test_audit/3_boundaries](test_audit/3_boundaries) | `custodes audit-tests test_pricing.py --target pricing.py` | `23 killed, 0 survived` |

## Does my code follow the rule for every input?

| Situation | Folder | Run | Look for |
|---|---|---|---|
| Free shipping fails at exactly 50.00. | [broken_code/1_wrong](broken_code/1_wrong) | `custodes audit shipping.py` | `counterexample: total=5000` |
| The fix is proved for every order. | [broken_code/2_fixed](broken_code/2_fixed) | `custodes audit shipping.py` | `VERIFIED_PROVEN` |
| Code with a loop is tested on samples, not proved. | [broken_code/3_loop](broken_code/3_loop) | `custodes audit priciest.py` | `VERIFIED_BOUNDED` |

## Does my contract say enough?

| Situation | Folder | Run | Look for |
|---|---|---|---|
| The discount rule would accept `return 0`. | [quickstart/1_weak](quickstart/1_weak) | `custodes audit discount.py` | `MKS 0.38 (3/8)` |
| The exact rule finds a rounding bug that the weak one hid. | [quickstart/2_exact](quickstart/2_exact) | `custodes audit discount.py` | `counterexample: price=1, percent=1` |
| With the code fixed, everything passes. | [quickstart/3_fixed](quickstart/3_fixed) | `custodes audit discount.py` | `Verdict: PASSED` |
| `result >= 0` catches almost nothing in a fee function. | [weak_contract/1_weak](weak_contract/1_weak) | `custodes audit fee.py` | `MKS 0.10 (2/20)` |
| One rule for each case catches every planted bug. | [weak_contract/3_exact](weak_contract/3_exact) | `custodes audit fee.py` | `MKS 1.00 (20/20)` |
| A percentage between 0 and 1 allows no whole number at all. | [no_valid_input/1_typo](no_valid_input/1_typo) | `custodes audit discount.py` | `VACUOUS_PRECONDITION` |
| The promise never mentions the result. | [always_true/1_inputs_only](always_true/1_inputs_only) | `custodes audit withdraw.py` | `TAUTOLOGICAL_POSTCONDITION` |
| An old rule was left next to the new one. | [contradiction/1_stale](contradiction/1_stale) | `custodes audit late_fee.py` | `UNSATISFIABLE_SPEC` |
| Nothing is said about values outside the range. | [several_answers/1_missing_case](several_answers/1_missing_case) | `custodes audit clamp.py` | `UNDERSPECIFIED_OUTPUT` |
| The rule divides by zero when nobody has voted. | [crash_and_redundant/1_crash](crash_and_redundant/1_crash) | `custodes audit rating.py` | `PARTIAL_CLAUSE` |

The other numbered folders next to these hold the steps in between, and the fixes.

## Do two versions of a rule mean the same?

| Situation | Folder | Run | Look for |
|---|---|---|---|
| Two people read "50 or more" differently. | [compare](compare) | `custodes diff shipping_a.py shipping_b.py` | `input: total=50` |
| A rewrite that changes nothing. | [compare](compare) | `custodes diff shipping_a.py refactor_1.py` | `Verdict: EQUIVALENT` |
| A rewrite that no longer accepts an empty cart. | [compare](compare) | `custodes diff shipping_a.py refactor_2.py` | `input: total=0` |
| Five readings of one ticket, turned into questions. | [ambiguity](ambiguity) | `python readings.py` | `Questions (3)` |

## Can I trust what the agent did?

| Situation | Folder | Run | Look for |
|---|---|---|---|
| Three functions in one pull request: one wrong, one weak, one that passes. | [pull_request](pull_request) | `custodes audit checkout` | `IMPL_VIOLATION in` |
| The one that passes has a bug too, because its rule was copied from the code. | [pull_request](pull_request) | `custodes diff my_points.py checkout/points.py` | `input: total=10000` |
| The agent changed the rule instead of fixing the code. | [agent/gaming](agent/gaming) | `custodes diff approved.py bent_contract.py` | `input: total=5000` |
| What an agent sees when it calls Custodes as a tool. | [agent](agent) | `python call_audit.py 1_first_try/withdraw.py` | `passed: False` |

The folder [agent](agent) also has the rules for `CLAUDE.md` and a hook for Claude Code.

## Where does it fit in my work?

| Situation | Folder | Run | Look for |
|---|---|---|---|
| A caller breaks a contract while the tests run. | [runtime_checks/always_on](runtime_checks/always_on) | `python -m pytest -q test_cart.py` | `ContractViolation` |
| One weak contract fails the build. | [ci](ci) | `custodes audit billing` | `MKS 0.10 (1/10)` |
| Contracts written with deal (needs `pip install deal`). | [libraries](libraries) | `custodes audit shipping.py --libraries deal` | `MKS 0.05 (1/19)` |
| A contract for a solver, compared with the Python one. | [smtlib](smtlib) | `custodes diff shipping.py shipping.smt2` | `Verdict: EQUIVALENT` |
| One line for each function, from a Python script. | [python_api](python_api) | `python spec_summary.py pricing.py` | `kill score: 0.125` |
| A reward that empty specs cannot win. | [rlvr](rlvr) | `python reward.py` | `VACUOUS_PRECONDITION` |

The folder [ci](ci) also has two GitHub workflows that you can copy.

## When should I not trust a green result?

| Situation | Folder | Run | Look for |
|---|---|---|---|
| The rule was copied from the code, with its bug. | [trust](trust) | `custodes audit copied.py` | `Verdict: PASSED` |
| The bug needs a list of 9 elements, and samples have at most 8. | [trust](trust) | `custodes audit count.py` | `Verdict: PASSED` |
| Python rounds, so an exact rule about floats fails. | [trust](trust) | `custodes audit third.py` | `float -> Real abstraction` |

The folder [problems](problems) has one file for each error message in the manual's
[list of problems](../MANUAL.md#8-when-something-goes-wrong).
