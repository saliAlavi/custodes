"""The spec-adapter port and the suffix -> adapter registry.

An adapter turns one source file (Python with contracts, SMT-LIB2, ...) into
:class:`~custodes.ir.schema.FunctionUnit`\\ s.  Adapters never execute the file.

**Adding a spec language** (ARCHITECTURE.md §6): implement :class:`SpecAdapter`
in ``adapters/<lang>_adapter.py`` and add one entry per file suffix to
:data:`ADAPTER_REGISTRY`, e.g.::

    ".smt2": "custodes.adapters.smtlib_adapter:SmtLibAdapter",

Entries are ``"module:Class"`` paths that are imported on first use, so adapter
modules may import this module without an import cycle, and loading one file
type never imports the others.
"""

from __future__ import annotations

import importlib
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from custodes.errors import AdapterError, SpecParseError
from custodes.ir.module_scope import ContractLibrary
from custodes.ir.schema import FunctionUnit

__all__ = [
    "ADAPTER_REGISTRY",
    "AdapterOptions",
    "AdapterResult",
    "SpecAdapter",
    "adapter_for",
    "load_path",
    "read_bytes",
    "read_text",
]


@dataclass(frozen=True)
class AdapterOptions:
    """What an adapter reads, beyond the defaults.

    Attributes:
        contract_libraries: Python contract libraries whose decorators are read as
            contracts too (``icontract``, ``deal``; ADR 0026).  Adapters for other
            languages ignore it.
    """

    contract_libraries: frozenset[ContractLibrary] = frozenset()


@dataclass(frozen=True)
class AdapterResult:
    """What an adapter extracted from one source.

    Attributes:
        units: Successfully loaded functions, in source order.
        errors: One :class:`SpecParseError` (with path and line) per function or
            file that could not be loaded.  Other functions still load.
        unread_contracts: Library -> number of functions whose only contracts come
            from that library, which was not in
            :attr:`AdapterOptions.contract_libraries`, so they were not read.
    """

    units: list[FunctionUnit]
    errors: list[SpecParseError]
    unread_contracts: Mapping[ContractLibrary, int] = field(default_factory=dict)


class SpecAdapter(Protocol):
    """Port: loads spec'd functions from source text or a file."""

    suffixes: tuple[str, ...]
    """File suffixes (lower case, with the dot) this adapter handles."""

    def __init__(self, options: AdapterOptions | None = None) -> None:
        """Create an adapter that reads what ``options`` ask for (defaults if ``None``)."""
        ...

    def load_source(self, source: str, *, origin: str | None = None) -> AdapterResult:
        """Extract units from ``source``; ``origin`` is the path reported in locations."""
        ...

    def load_path(self, path: Path) -> AdapterResult:
        """Read ``path`` and extract its units.

        Raises:
            AdapterError: if the file cannot be read or decoded.
        """
        ...


ADAPTER_REGISTRY: dict[str, str] = {
    ".py": "custodes.adapters.python_adapter:PythonAdapter",
    ".smt2": "custodes.adapters.smtlib_adapter:SmtLibAdapter",
    ".smt": "custodes.adapters.smtlib_adapter:SmtLibAdapter",
}
"""File suffix (lower case) -> ``"module:Class"`` of the adapter that loads it."""


def adapter_for(path: Path | str, options: AdapterOptions | None = None) -> SpecAdapter:
    """Return a new adapter instance for ``path``, chosen by its (case-insensitive) suffix.

    ``options`` are passed to the adapter (``None``: the defaults).

    Raises:
        AdapterError: if no registered adapter handles the suffix, or the
            registered adapter cannot be imported.
    """
    suffix = Path(path).suffix.lower()
    reference = ADAPTER_REGISTRY.get(suffix)
    if reference is None:
        known = ", ".join(sorted(ADAPTER_REGISTRY))
        raise AdapterError(
            f"no spec adapter for `{path}` (suffix `{suffix or '<none>'}`); supported: {known}"
        )
    adapter_class = _import_adapter(reference)
    adapter: SpecAdapter = adapter_class(options)
    return adapter


def load_path(path: Path | str, options: AdapterOptions | None = None) -> AdapterResult:
    """Load one file with the adapter registered for its suffix (with ``options``).

    Raises:
        AdapterError: if no adapter handles the suffix or the file is unreadable.
    """
    return adapter_for(path, options).load_path(Path(path))


def read_bytes(path: Path) -> bytes:
    """Read a regular file's bytes for an adapter, without ever blocking.

    The file is opened non-blocking and checked with ``fstat`` before it is read,
    so a FIFO, socket or device that happens to have a spec suffix is refused
    instead of waiting forever for a writer.

    Raises:
        AdapterError: if the file cannot be opened or read, or is not a regular
            file (``not a regular file (a FIFO)``, ``(a directory)``, ...).
    """
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise AdapterError(f"cannot read `{path}`: {exc}") from exc
    try:
        mode = os.fstat(descriptor).st_mode
        if not stat.S_ISREG(mode):
            raise AdapterError(f"cannot read `{path}`: not a regular file ({_file_kind(mode)})")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            return handle.read()
    except OSError as exc:
        raise AdapterError(f"cannot read `{path}`: {exc}") from exc
    finally:
        os.close(descriptor)


def read_text(path: Path) -> str:
    """Read a UTF-8 text file for an adapter (a regular file only, see :func:`read_bytes`).

    Raises:
        AdapterError: if the file cannot be read or is not valid UTF-8.
    """
    data = read_bytes(path)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AdapterError(f"cannot read `{path}`: {exc}") from exc


def _file_kind(mode: int) -> str:
    """``a FIFO``, ``a directory``, ... for a file mode that is not a regular file."""
    kinds = (
        (stat.S_ISDIR, "a directory"),
        (stat.S_ISFIFO, "a FIFO"),
        (stat.S_ISSOCK, "a socket"),
        (stat.S_ISCHR, "a character device"),
        (stat.S_ISBLK, "a block device"),
    )
    return next((name for test, name in kinds if test(mode)), "a special file")


def _import_adapter(reference: str) -> type[SpecAdapter]:
    """Import the adapter class named by a ``"module:Class"`` registry entry."""
    module_name, _, class_name = reference.partition(":")
    try:
        adapter_class: type[SpecAdapter] = getattr(importlib.import_module(module_name), class_name)
    except (ImportError, AttributeError) as exc:
        raise AdapterError(f"cannot load spec adapter `{reference}`: {exc}") from exc
    return adapter_class
