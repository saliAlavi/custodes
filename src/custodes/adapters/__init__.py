"""Spec adapters: load spec'd functions from source files without executing them.

The public surface is the port and registry in :mod:`custodes.adapters.base`;
concrete adapters (:mod:`custodes.adapters.python_adapter`, ...) are imported
lazily through :data:`ADAPTER_REGISTRY` when a file of their suffix is loaded.
"""

from custodes.adapters.base import (
    ADAPTER_REGISTRY,
    AdapterResult,
    SpecAdapter,
    adapter_for,
    load_path,
)

__all__ = ["ADAPTER_REGISTRY", "AdapterResult", "SpecAdapter", "adapter_for", "load_path"]
