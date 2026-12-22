"""Run pytest for ``custodes audit-tests``, watching the imports of some files (ADR 0022 §6).

:class:`custodes.runtime.pytest_runner.PytestRunner` copies this file into a private
temporary directory and runs ``PYTHON custodes_pytest_bootstrap.py RUN.json``, so it uses the
standard library only (and pytest): the interpreter that runs the tests (the project's own)
need not have Custodes installed.  It does not import any part of Custodes.

``RUN.json`` holds:

* ``test_files`` -- the files to run;
* ``served`` -- a list of ``{"path", "source"}``: target files whose imports are watched.
  When the test process's own import system resolves a module name to one of these files
  (under any name, through any finder: ``sys.path``, an editable install, pytest's
  assertion rewriter, a project's import hook), the import is recorded, and when ``source``
  is given (a mutant) the module runs that text in place of the file's own, through the same
  kind of loader (so a project's source transformation still applies).  Its ``__file__``
  stays the file and :mod:`linecache` holds the mutant's text (``inspect.getsource`` and
  tracebacks show the code that runs); the file itself is never changed, and no bytecode is
  read or written for it.  A loader that cannot run given text leaves the original code in
  place and is reported (``unserved``).  A name that does not resolve to a served file is
  never touched, so nothing is shadowed;
* ``result`` -- where to write the outcome;
* ``basetemp`` -- pytest's ``--basetemp`` (inside the run's private directory);
* ``output_dir`` -- where report and log files that the project's pytest options ask for
  (``--junitxml``, ``log_file``, ``--debug``, ...) are written, in place of the project;
* ``cache_dir`` -- pytest's cache directory for this run alone (empty at the start);
* ``memory_mb``, ``cpu_s`` -- resource limits, applied where the platform has them;
* ``hypothesis_seed`` -- the seed of Hypothesis' pytest plugin, when it is loaded;
* ``watch_fd`` -- the read end of a pipe whose write end the parent holds: when the parent
  ends (even by ``SIGKILL``), the whole process group of the run is killed.

The options are set on the parsed configuration, not the command line, and only for the
plugins pytest actually loaded (by entry point, ``-p``, ``PYTEST_PLUGINS`` or
``pytest_plugins``): xdist never starts workers, pytest-cov never measures or writes,
``--pastebin`` sends nothing, and options that a project blocks or does not have are left
alone.

The outcome (JSON): ``exit_code``, ``failed`` (node ids in the order they failed),
``timed_out`` (those that pytest-timeout stopped), ``passed``, ``skipped``, ``imported``
(the served paths that were imported), ``unserved`` (served path -> the loader that could
not run its mutant) and ``collection_errors``.  The process exits with pytest's own status.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import linecache
import operator
import os
import signal
import sys
import threading
import tokenize
from collections.abc import Generator, Iterable, Sequence
from importlib.machinery import ModuleSpec
from types import ModuleType
from typing import Any, SupportsIndex

_MIB = 1024 * 1024
_CPU_HARD_EXTRA_S = 5
_MAX_DETAIL = 2000

_OUTPUT_OPTIONS = (
    ("xmlpath", "junit.xml"),  # --junitxml
    ("log_file", "pytest.log"),  # --log-file / log_file
    ("debug", "pytestdebug.log"),  # --debug
    ("htmlpath", "report.html"),  # pytest-html --html
    ("json_report_file", "report.json"),  # pytest-json-report
    ("report_log", "report-log.jsonl"),  # pytest-reportlog --report-log
)
"""pytest option destinations that name a file to write, and the name used in its place."""

_SINGLE_PROCESS: tuple[tuple[str, object], ...] = (
    ("numprocesses", 0),  # xdist -n
    ("distload", False),  # xdist -d
    ("dist", "no"),  # xdist --dist
    ("tx", []),  # xdist --tx
    ("looponfail", False),  # xdist -f
)
"""Option values that keep pytest-xdist from running the tests in other processes."""

_TIMEOUT_MESSAGE = "from pytest-timeout."
"""The end of the failure message of a test that pytest-timeout stopped."""

_REWRITER = ("_pytest.assertion.rewrite", "AssertionRewritingHook")
"""pytest's assertion rewriter: its loader rewrites ``assert`` statements only (their
messages), so a mutant it would load runs through a plain source loader instead."""


def _key(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _stem(path: str) -> str:
    """The last part of the module name a file is imported under (its package for
    ``__init__.py``)."""
    directory, name = os.path.split(path)
    if name == "__init__.py":
        return os.path.basename(directory)
    return name[:-3] if name.endswith(".py") else name


def _encoded(source: str) -> bytes:
    """``source`` as bytes in the encoding its coding cookie declares, so that Python decodes
    them exactly as it decodes the file (a ``latin-1`` file stays ``latin-1``)."""
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(source.encode("utf-8")).readline)
    except SyntaxError:
        encoding = "utf-8"
    if encoding == "utf-8-sig":
        encoding = "utf-8"
    try:
        return source.encode(encoding)
    except (LookupError, UnicodeEncodeError):
        return source.encode("utf-8")


class MutantLoader(importlib.machinery.SourceFileLoader):
    """Loads a module from its own path, but runs the given text in place of the file's.

    Subclassed (:func:`mutant_loader`) with a project's own ``SourceFileLoader`` subclass, it
    keeps that loader's source transformation and replaces only the text it reads.
    """

    def __init__(self, fullname: str, path: str, source: str) -> None:
        """Remember the text to run for ``path``."""
        super().__init__(fullname, path)
        self._mutant_text = source
        self._mutant_bytes = _encoded(source)

    def get_data(self, path: str) -> bytes:
        """The mutant's text for the module's own path; any other file as it is (package
        data)."""
        if path == self.path:
            return self._mutant_bytes
        return super().get_data(path)

    def path_stats(self, path: str) -> dict[str, Any]:
        """Raise ``OSError``: without the file's stats, no cached bytecode (which holds the
        original code) is read and none is written."""
        raise OSError(f"no bytecode is read or written for a mutant ({path})")

    def set_data(self, path: str, data: object, *, _mode: int = 0o666) -> None:
        """Write nothing (a mutant's bytecode must never be cached)."""

    def exec_module(self, module: ModuleType) -> None:
        """Put the mutant's text into :mod:`linecache` (for ``inspect.getsource``, decorators
        that rebuild a function from its source, and tracebacks), then run the module."""
        text = self._mutant_text
        # ``mtime`` None: ``linecache.checkcache`` keeps the entry (it is not the file's).
        linecache.cache[self.path] = (len(text), None, text.splitlines(True), self.path)
        super().exec_module(module)


def mutant_loader(spec: ModuleSpec, fullname: str, source: str) -> object | str:
    """A loader that runs ``source`` for ``spec`` through the same kind of loader, or the
    name of the loader class when that cannot be done."""
    loader = spec.loader
    origin = str(spec.origin)
    kind = type(loader)
    name = f"{kind.__module__}.{kind.__qualname__}"
    if kind is importlib.machinery.SourceFileLoader or (kind.__module__, kind.__name__) == (
        _REWRITER
    ):
        return MutantLoader(fullname, origin, source)
    if isinstance(loader, importlib.machinery.SourceFileLoader):
        try:
            serving = type(f"Mutant{kind.__name__}", (MutantLoader, kind), {})
            built: object = serving(fullname, origin, source)
        except Exception:  # a loader class Custodes cannot extend or build
            return name
        return built
    return name


class ServingFinder:
    """A ``sys.meta_path`` finder that watches the imports of the served files.

    For a name whose last part is the stem of a served file, it asks the finders after it
    where the name would come from.  Only when that is a served file does it record the
    import and, for a mutant, return a spec that runs the mutant's text; otherwise the import
    goes on as if it were not there.
    """

    def __init__(self, served: Sequence[dict[str, Any]]) -> None:
        """Watch ``served`` (a list of ``{"path", "source"}``)."""
        self._by_path = {_key(str(entry["path"])): entry for entry in served}
        self._stems = {_stem(str(entry["path"])) for entry in served}
        self._local = threading.local()
        self.imported: list[str] = []
        self.unserved: dict[str, str] = {}

    def find_spec(
        self, fullname: str, path: Sequence[str] | None, target: ModuleType | None = None
    ) -> ModuleSpec | None:
        """A spec for a served file (running the mutant's text), else ``None``."""
        if fullname.rpartition(".")[2] not in self._stems or getattr(self._local, "busy", False):
            return None
        self._local.busy = True
        try:
            spec = self._spec_elsewhere(fullname, path, target)
        finally:
            self._local.busy = False
        if spec is None or spec.origin is None or not spec.has_location:
            return None
        entry = self._by_path.get(_key(spec.origin))
        if entry is None:
            return None
        served_path = str(entry["path"])
        if served_path not in self.imported:
            self.imported.append(served_path)
        source = entry.get("source")
        if source is None:
            return spec
        loader = mutant_loader(spec, fullname, str(source))
        if isinstance(loader, str):
            self.unserved[served_path] = loader
            return spec
        return importlib.util.spec_from_file_location(
            fullname,
            spec.origin,
            loader=loader,  # type: ignore[arg-type]
            submodule_search_locations=spec.submodule_search_locations,
        )

    def _spec_elsewhere(
        self, fullname: str, path: Sequence[str] | None, target: ModuleType | None
    ) -> ModuleSpec | None:
        for finder in list(sys.meta_path):
            if finder is self:
                continue
            find = getattr(finder, "find_spec", None)
            if find is None:
                continue
            spec = find(fullname, path, target)
            if spec is not None:
                return spec  # type: ignore[no-any-return]
        return None

    def invalidate_caches(self) -> None:
        """Nothing is cached."""


class FrontPinned(list[Any]):
    """``sys.meta_path`` with :class:`ServingFinder` kept first.

    pytest inserts its assertion rewriter at the front of ``sys.meta_path`` after the
    bootstrap starts (and a project's ``conftest.py`` may insert its own finder there).  A
    finder in front of :class:`ServingFinder` would load the files it rewrites (registered
    modules, ``python_files`` matches, plugins) without the import being watched; inserted at
    index 0, it goes right after :class:`ServingFinder`, which still asks it first.
    """

    def __init__(self, items: Iterable[Any], front: object) -> None:
        """The finders ``items``, of which ``front`` is the first."""
        super().__init__(items)
        self._front = front

    def insert(self, index: SupportsIndex, item: Any) -> None:
        """Insert ``item``, but never ahead of the pinned finder."""
        position = operator.index(index)
        if position < 0:
            position = max(0, position + len(self))
        if position == 0 and item is not self._front and self and self[0] is self._front:
            position = 1
        super().insert(position, item)


class Recorder:
    """A pytest plugin that counts the outcomes of the tests."""

    def __init__(self) -> None:
        """Start with no outcomes."""
        self.failed: list[str] = []
        self.timed_out: list[str] = []
        self.passed = 0
        self.skipped = 0
        self.collection_errors: list[str] = []

    def pytest_runtest_logreport(self, report: Any) -> None:
        """Count one phase (setup, call, teardown) of one test."""
        if report.failed:
            if report.nodeid not in self.failed:
                self.failed.append(report.nodeid)
            text = str(getattr(report, "longreprtext", ""))
            if _TIMEOUT_MESSAGE in text and report.nodeid not in self.timed_out:
                self.timed_out.append(report.nodeid)
        elif report.skipped:
            self.skipped += 1
        elif report.when == "call" and report.passed:
            self.passed += 1

    def pytest_collectreport(self, report: Any) -> None:
        """Keep the first lines of each collection error."""
        if report.failed:
            text = str(report.longrepr)[-_MAX_DETAIL:]
            self.collection_errors.append(f"{report.nodeid}: {text}")


def run_control(
    pytest: Any, *, output_dir: str | None, cache_dir: str | None, hypothesis_seed: int | None
) -> object:
    """A pytest plugin that sets the run's options on the parsed configuration (see the
    module docstring), before any plugin acts on them."""

    class RunControl:
        @pytest.hookimpl(hookwrapper=True)  # type: ignore[untyped-decorator]
        def pytest_load_initial_conftests(self, early_config: Any) -> Generator[None, Any, None]:
            # pytest-cov starts measuring in its own (tryfirst) implementation of this hook.
            namespace = early_config.known_args_namespace
            if hasattr(namespace, "no_cov"):
                namespace.no_cov = True
            yield

        # trylast: inside helpconfig's wrapper, which opens the --debug file after this.
        @pytest.hookimpl(hookwrapper=True, trylast=True)  # type: ignore[untyped-decorator]
        def pytest_cmdline_parse(self) -> Generator[None, Any, None]:
            outcome = yield
            try:
                config = outcome.get_result()
            except BaseException:  # pytest reports its own usage error
                return
            control_options(config, output_dir, cache_dir, hypothesis_seed, pytest)

    return RunControl()


def control_options(
    config: Any,
    output_dir: str | None,
    cache_dir: str | None,
    hypothesis_seed: int | None,
    pytest: Any,
) -> None:
    """Set the run's options on ``config`` (parsed, not yet configured)."""
    option = config.option
    if output_dir:
        for dest, name in _OUTPUT_OPTIONS:
            value = getattr(option, dest, None)
            if dest == "log_file" and not value:
                try:
                    value = config.getini("log_file")
                except ValueError:  # pragma: no cover - no logging plugin
                    value = None
            if value:
                setattr(option, dest, os.path.join(output_dir, name))
    if getattr(option, "pastebin", None):
        option.pastebin = None
    for dest, value in _SINGLE_PROCESS:
        if hasattr(option, dest):
            setattr(option, dest, value)
    if hasattr(option, "no_cov"):
        option.no_cov = True
    if hypothesis_seed is not None and hasattr(option, "hypothesis_seed"):
        option.hypothesis_seed = hypothesis_seed
    if cache_dir:
        # The cache provider reads ``cache_dir`` when it configures; ``-o cache_dir=...``
        # would be an unknown option where a project disables the cache provider.
        values = getattr(config, "_inicache", None)
        if not isinstance(values, dict):
            raise pytest.UsageError(
                "Custodes cannot give this pytest version a private cache directory"
            )
        values["cache_dir"] = cache_dir


def apply_limits(memory_mb: int | None, cpu_s: int | None) -> None:
    """Limit address space and CPU time, and disable core dumps (POSIX only, best effort).

    ``None`` leaves that limit as it is (the sandbox mode has none, ADR 0024).
    """
    if sys.platform != "win32":
        import resource

        limits = [(resource.RLIMIT_CORE, 0, 0)]
        if cpu_s:
            limits.append((resource.RLIMIT_CPU, cpu_s, cpu_s + _CPU_HARD_EXTRA_S))
        if memory_mb:
            limits.append((resource.RLIMIT_AS, memory_mb * _MIB, memory_mb * _MIB))
        for kind, soft, hard in limits:
            try:
                _, current_hard = resource.getrlimit(kind)
                if current_hard != resource.RLIM_INFINITY:
                    hard = min(hard, current_hard)
                resource.setrlimit(kind, (min(soft, hard), hard))
            except (ValueError, OSError, OverflowError):
                continue


def pytest_arguments(test_files: Sequence[str], *, basetemp: str | None) -> list[str]:
    """The command line: stop at the first failure, no reordering, a private ``--basetemp``,
    then the files (after the options, so that no option of the project's ``addopts`` that
    takes an optional value, such as ``--debug``, can take a file as its value)."""
    arguments = ["-x", "-q", "-p", "no:randomly"]
    if basetemp:
        arguments.append(f"--basetemp={basetemp}")
    arguments.extend(test_files)
    return arguments


def watch_parent(fd: int) -> None:
    """Kill this run's whole process group when the parent ends (``fd`` reaches end of file:
    the parent held the only write end of the pipe).  POSIX only: on Windows the run's job
    object ends it with the parent."""

    def watch() -> None:
        try:
            identity = os.fstat(fd).st_ino
            while os.read(fd, 1):
                pass
            if os.fstat(fd).st_ino != identity:  # pragma: no cover - a test reused the fd
                return
        except OSError:  # a test closed the descriptor: stop watching
            return
        if sys.platform != "win32":
            os.killpg(os.getpgrp(), signal.SIGKILL)
        os._exit(1)  # pragma: no cover - not reached where killpg exists

    threading.Thread(target=watch, name="custodes-parent-watch", daemon=True).start()


def first_path_entry(script_directory: str, working_directory: str) -> None:
    """Make ``sys.path`` what ``python -m pytest`` would have: the working directory in place
    of this script's directory, which only a script run adds (not under ``-P`` or
    ``PYTHONSAFEPATH``, when nothing is replaced and the ``PYTHONPATH`` entries stay)."""
    if sys.path and _key(sys.path[0] or os.curdir) == _key(script_directory):
        sys.path[0] = working_directory


def main(argv: Sequence[str]) -> int:
    """Run the configured pytest session and write its outcome; return pytest's status."""
    with open(argv[1], encoding="utf-8") as handle:
        config = json.load(handle)
    if config.get("watch_fd") is not None:
        watch_parent(int(config["watch_fd"]))
    apply_limits(config.get("memory_mb"), config.get("cpu_s"))
    first_path_entry(os.path.dirname(os.path.abspath(__file__)), os.getcwd())
    finder = ServingFinder(config.get("served", []))
    sys.meta_path = FrontPinned([finder, *sys.meta_path], front=finder)
    recorder = Recorder()
    outcome: dict[str, Any] = {"exit_code": None}
    try:
        import pytest
    except ImportError as exc:
        if importlib.util.find_spec("pytest") is None:
            outcome["error"] = f"pytest is not installed in {sys.executable}: {exc}"
        else:
            outcome["error"] = f"pytest could not be imported in {sys.executable}: {exc}"
        _write(config["result"], outcome)
        return 4
    control = run_control(
        pytest,
        output_dir=config.get("output_dir"),
        cache_dir=config.get("cache_dir"),
        hypothesis_seed=config.get("hypothesis_seed"),
    )
    arguments = pytest_arguments(config["test_files"], basetemp=config.get("basetemp"))
    status = int(pytest.main(arguments, plugins=[recorder, control]))
    outcome.update(
        exit_code=status,
        failed=recorder.failed,
        timed_out=recorder.timed_out,
        passed=recorder.passed,
        skipped=recorder.skipped,
        imported=finder.imported,
        unserved=finder.unserved,
        collection_errors=recorder.collection_errors,
    )
    _write(config["result"], outcome)
    return status


def _write(path: str, outcome: dict[str, Any]) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(outcome, handle)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
