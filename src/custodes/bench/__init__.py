"""Custodes benchmark and RLVR reward harness (SPECS.md §7).

* :mod:`custodes.bench.schema`: task, trap and reward models (no Z3 import).
* :mod:`custodes.bench.reward`: :func:`~custodes.bench.reward.compute_rlvr_reward`,
  the deterministic RLVR reward of a candidate spec (SPECS.md §7.2).
* :mod:`custodes.bench.runner`: suite loading (``bench/datasets/*.jsonl``), task
  evaluation, suite metrics and scoring of externally generated candidates.

The package itself imports nothing, so ``custodes.bench.schema`` stays usable
without loading the solver.
"""
