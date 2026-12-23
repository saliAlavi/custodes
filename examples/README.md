# Three files to try first

| File | What it shows | Run from the root of the repository |
|---|---|---|
| [`withdraw.py`](withdraw.py) | A good contract: the code is proved right, and every planted bug is caught. | `custodes audit examples/withdraw.py` |
| [`weak_withdraw.py`](weak_withdraw.py) | The same code with a contract that says too little. The audit fails. | `custodes audit examples/weak_withdraw.py` |
| [`withdraw.smt2`](withdraw.smt2) | The good contract, written for a solver. | `custodes diff examples/withdraw.py examples/withdraw.smt2` |

These files are about contracts. To check **tests**, and for every other use, see the
[examples listed by situation](../docs/examples/README.md).
