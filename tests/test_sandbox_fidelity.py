"""The sandbox runs user code the way Python itself would (:mod:`custodes.runtime`).

Regression tests for the second adversarial review of the runtime lane.  Every
case below once made the worker behave differently from a plain Python process,
which produced counterexamples that do not reproduce, missed violations, or
mutants counted KILLED that are equivalent in Python (inflating the MKS):

* SANDBOX-ENCODING-COOKIE / SANDBOX-CODING-COOKIE: a PEP 263 coding declaration
  must not make the worker decode the module text a second time;
* SANDBOX-STDIO-STUBS: ``sys.stdin``/``sys.stdout``/``sys.stderr`` are real text
  streams (``.buffer``, ``.encoding``, ``.fileno()``) whose output is discarded;
* SANDBOX-MODULE-NOT-IN-SYS-MODULES: the module stays registered in
  ``sys.modules`` while its function is called (pickle, ``get_type_hints``);
* SANDBOX-PACKAGE-IMPORTS: modules inside packages load as ``python -m pkg.mod``
  run from the package root would load them (relative and absolute imports);
* WORKER-PATCHABLE-GLOBALS: monkeypatching builtins or the standard library
  cannot break the worker's protocol, serialisation or bookkeeping;
* CONFIG-UNBOUNDED-EXEC-TIMEOUTS: execution limits the configuration accepts
  work; infinite or overflowing ones are rejected when the configuration is built.

Real worker processes and real Python subprocesses for the ground truth; nothing
is mocked.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from pydantic import JsonValue, ValidationError

from custodes.config import MAX_EXEC_MEMORY_MB, MAX_EXEC_TIMEOUT_S, AuditConfig
from custodes.errors import ExecutionError
from custodes.runtime import ExecOutcome, ExecutionJob, SubprocessExecutor
from custodes.runtime.worker import (
    TARGET_MODULE_NAME,
    ModuleLayout,
    module_layout,
    utf8_module_text,
)

CONFIG = AuditConfig(exec_timeout_s=1.0, exec_total_timeout_s=60.0)

FIRST_RANDOM_AFTER_SEED_0 = 0.8444218515250481
"""``random.seed(0); random.random()`` -- the worker seeds ``random`` per module load."""


def make_job(
    source: str,
    function: str,
    inputs: list[dict[str, JsonValue]],
    *,
    module_path: str | Path | None = None,
) -> ExecutionJob:
    return ExecutionJob(
        module_source=textwrap.dedent(source),
        function_name=function,
        inputs=inputs,
        module_path=None if module_path is None else str(module_path),
    )


def ok_values(outcomes: list[ExecOutcome]) -> list[JsonValue]:
    assert all(o.status == "ok" for o in outcomes), outcomes
    return [o.value for o in outcomes]


def run(*jobs: ExecutionJob, config: AuditConfig = CONFIG) -> list[list[ExecOutcome]]:
    return SubprocessExecutor(config).run(list(jobs))


def real_python(module: Path, function: str, inputs: list[dict[str, JsonValue]]) -> JsonValue:
    """Ground truth: import ``module`` normally in a fresh interpreter and call ``function``.

    The interpreter's stdin, stdout and stderr are ``/dev/null`` (as a CI job's
    might be); the results travel through a file.
    """
    result = module.parent / f"{module.stem}.ground-truth.json"
    script = textwrap.dedent(
        """
        import importlib.util, json, sys
        spec = importlib.util.spec_from_file_location(sys.argv[1], sys.argv[2])
        module = importlib.util.module_from_spec(spec)
        sys.modules[sys.argv[1]] = module
        spec.loader.exec_module(module)
        function = getattr(module, sys.argv[3])
        values = [function(**arguments) for arguments in json.loads(sys.argv[4])]
        with open(sys.argv[5], "w", encoding="utf-8") as handle:
            json.dump(values, handle)
        """
    )
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            script,
            module.stem,
            str(module),
            function,
            json.dumps(inputs),
            str(result),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=120,
    )
    value: JsonValue = json.loads(result.read_text(encoding="utf-8"))
    return value


# ---------------------------------------------------------------------------
# SANDBOX-ENCODING-COOKIE / SANDBOX-CODING-COOKIE
# ---------------------------------------------------------------------------

LATIN1_BODY = """\
def accents(n: int) -> list:
    out = ""
    for _ in range(n):
        out += "\xe9"
    return [out, len(out), accents.__code__.co_firstlineno]
"""


def decoded_like_the_adapter(path: Path) -> str:
    """The text ``PythonAdapter`` hands to the sandbox: the bytes decoded per PEP 263."""
    import io
    import tokenize

    data = path.read_bytes()
    encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
    return data.decode(encoding)


@pytest.mark.parametrize(
    "header",
    [
        "# -*- coding: latin-1 -*-\n",
        "#!/usr/bin/env python3\n# -*- coding: iso-8859-15 -*-\n",
        "\n# vim: set fileencoding=cp1252 :\n",
    ],
    ids=["line-1", "line-2-after-shebang", "vim-style-after-blank-line"],
)
def test_a_module_with_a_coding_declaration_runs_the_text_python_runs(
    tmp_path: Path, header: str
) -> None:
    path = tmp_path / "accents.py"
    path.write_bytes((header + LATIN1_BODY).encode("latin-1"))
    text = decoded_like_the_adapter(path)
    inputs: list[dict[str, JsonValue]] = [{"n": 1}, {"n": 2}]
    truth = real_python(path, "accents", inputs)
    assert truth == [["é", 1, header.count("\n") + 1], ["éé", 2, header.count("\n") + 1]]
    from_file, from_text, mutant = run(
        make_job(text, "accents", inputs, module_path=path),
        make_job(text, "accents", inputs),
        # A mutant's module text comes from ast.unparse and has no declaration.
        make_job(text.replace("out += ", "out = out + "), "accents", inputs, module_path=path),
    )
    assert ok_values(from_file) == truth
    assert ok_values(from_text) == truth
    assert ok_values(mutant) == truth


def test_a_declaration_the_text_cannot_be_encoded_in_is_ignored_like_compile_does() -> None:
    """``compile(text)`` ignores the declaration of an already decoded text (audit_source)."""
    source = "# coding: ascii\ndef f() -> list:\n    return ['\u20ac', len('\u20ac')]\n"
    [outcomes] = run(make_job(source, "f", [{}]))
    assert ok_values(outcomes) == [["\u20ac", 1]]


def test_a_coding_comment_after_a_line_of_code_is_not_a_declaration(tmp_path: Path) -> None:
    source = "X = 1\n# coding: latin-1\ndef f() -> str:\n    return '\xe9'\n"
    path = tmp_path / "late.py"
    path.write_bytes(source.encode("utf-8"))
    assert real_python(path, "f", [{}]) == ["é"]
    [outcomes] = run(make_job(source, "f", [{}], module_path=path))
    assert ok_values(outcomes) == ["é"]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("# -*- coding: latin-1 -*-\nX = 1\n", "# -*- coding: utf-8 -*-\nX = 1\n"),
        ("#!python\n# coding=cp1252\nX = 1\n", "#!python\n# coding=utf-8\nX = 1\n"),
        ("\ufeff# coding: latin-1\n", "\ufeff# coding: utf-8\n"),
        ("# coding: UTF_8\nX = 1\n", "# coding: UTF_8\nX = 1\n"),
        ("# coding: utf-8-sig\n", "# coding: utf-8-sig\n"),
        ("X = 1\n# coding: latin-1\n", "X = 1\n# coding: latin-1\n"),
        ("\n\n# coding: latin-1\n", "\n\n# coding: latin-1\n"),
        ("X = 1  # coding: latin-1\n", "X = 1  # coding: latin-1\n"),
        ("# coding: no-such-codec\n", "# coding: utf-8\n"),
        ("", ""),
    ],
)
def test_utf8_module_text_rewrites_only_a_real_declaration(source: str, expected: str) -> None:
    assert utf8_module_text(source) == expected


def test_a_latin1_module_that_violates_its_contract_fails_the_audit(tmp_path: Path) -> None:
    """End to end (the reported case): the gate must not pass a contract Python violates."""
    from custodes.api import audit_paths
    from custodes.reporting.models import VerificationStatus

    path = tmp_path / "latin1.py"
    path.write_bytes(
        (
            "# -*- coding: latin-1 -*-\n"
            "from custodes import ensures, requires\n\n\n"
            '@requires("0 <= n and n <= 3")\n'
            '@ensures("len(result) == 2 * n")\n'
            "def accents(n: int) -> str:\n"
            '    out = ""\n'
            "    for _ in range(n):\n"
            '        out += "\xe9"\n'
            "    return out\n"
        ).encode("latin-1")
    )
    report = audit_paths([path], config=AuditConfig(dynamic_samples=20, max_mutants=5))
    [function] = report.functions
    assert function.verification is not None
    assert function.verification.status is VerificationStatus.VIOLATED
    assert not report.passed


# ---------------------------------------------------------------------------
# SANDBOX-STDIO-STUBS
# ---------------------------------------------------------------------------

STDIO_SOURCE = """
import io
import os
import sys


def streams(n: int) -> list:
    out, err, inp = sys.stdout, sys.stderr, sys.stdin
    written = out.buffer.write(b'{"t":"job","job":0,"outcomes":[]}\\n')
    out.write("text " * n + "\\n")
    print("printed", n, flush=True)
    os.write(out.fileno(), b'{"t":"job","job":0,"outcomes":[]}\\n')
    err.buffer.write(b"stderr bytes\\n")
    os.write(err.fileno(), b"stderr through its descriptor\\n")
    err.flush()
    return [
        [isinstance(s, io.TextIOWrapper) for s in (out, err, inp)],
        [isinstance(s.buffer, io.BufferedIOBase) for s in (out, err, inp)],
        [isinstance(s.fileno(), int) for s in (out, err, inp)],
        [s.encoding.lower() == out.encoding.lower() for s in (err, inp)],
        [out.errors, err.errors, inp.errors],
        [s.isatty() for s in (out, err, inp)],
        [out.writable(), err.writable(), inp.readable(), inp.writable()],
        [out.line_buffering, err.line_buffering],
        [inp.read(), len(inp.buffer.read()), inp.readline()],
        written,
        len(out.encoding) > 0,
    ]
"""


def test_user_code_sees_real_text_streams_like_a_python_process(tmp_path: Path) -> None:
    path = tmp_path / "streams.py"
    path.write_text(textwrap.dedent(STDIO_SOURCE), encoding="utf-8")
    inputs: list[dict[str, JsonValue]] = [{"n": 1}, {"n": 3}]
    truth = real_python(path, "streams", inputs)
    [outcomes] = run(make_job(STDIO_SOURCE, "streams", inputs, module_path=path))
    assert ok_values(outcomes) == truth


def test_a_correct_function_that_writes_bytes_to_stdout_is_not_a_violation() -> None:
    """The reported case: ``sys.stdout.buffer`` and ``sys.stdout.encoding`` used to fail."""
    source = """
    import sys

    def double(n: int) -> int:
        total = 0
        for _ in range(2):
            total += n
        sys.stdout.buffer.write(b"doubled\\n")
        sys.stderr.write(sys.stdout.encoding.lower() + "\\n")
        return total
    """
    [outcomes] = run(make_job(source, "double", [{"n": 0}, {"n": 1}, {"n": 100}]))
    assert ok_values(outcomes) == [0, 2, 200]


# ---------------------------------------------------------------------------
# SANDBOX-MODULE-NOT-IN-SYS-MODULES
# ---------------------------------------------------------------------------

REGISTERED_SOURCE = """
from __future__ import annotations

import copy
import inspect
import pickle
import sys
import typing
from dataclasses import dataclass


@dataclass
class Box:
    value: int


@dataclass
class Holder:
    box: Box


def roundtrip(x: int) -> list:
    me = sys.modules[__name__]
    return [
        pickle.loads(pickle.dumps(Box(x))).value,
        pickle.loads(pickle.dumps(roundtrip)) is roundtrip,
        copy.deepcopy(Holder(Box(x))).box.value,
        typing.get_type_hints(Holder)["box"] is Box,
        inspect.getmodule(Box) is me,
        me.roundtrip is roundtrip,
        __name__,
    ]
"""


def test_the_module_is_registered_while_its_function_is_called(tmp_path: Path) -> None:
    path = tmp_path / "registered.py"
    path.write_text(textwrap.dedent(REGISTERED_SOURCE), encoding="utf-8")
    inputs: list[dict[str, JsonValue]] = [{"x": 0}, {"x": 7}]
    truth = real_python(path, "roundtrip", inputs)
    assert truth == [
        [0, True, 0, True, True, True, "registered"],
        [7, True, 7, True, True, True, "registered"],
    ]
    [outcomes] = run(make_job(REGISTERED_SOURCE, "roundtrip", inputs))
    # Only __name__ differs: the worker runs every module as TARGET_MODULE_NAME.
    assert ok_values(outcomes) == [
        [0, True, 0, True, True, True, TARGET_MODULE_NAME],
        [7, True, 7, True, True, True, TARGET_MODULE_NAME],
    ]


def test_the_registration_is_replaced_between_jobs() -> None:
    first = """
    import sys
    LEFT_BEHIND = 1

    def names() -> list:
        return sorted(n for n in vars(sys.modules[__name__]) if not n.startswith("_"))
    """
    broken = "import sys\nBROKEN = 1\nraise RuntimeError('no')\ndef names(): return []\n"
    second = first.replace("LEFT_BEHIND", "OWN")
    a, b, c = run(
        make_job(first, "names", [{}]),
        make_job(broken, "names", [{}]),
        make_job(second, "names", [{}]),
    )
    assert ok_values(a) == [["LEFT_BEHIND", "names", "sys"]]
    assert b[0].status == "error"
    assert ok_values(c) == [["OWN", "names", "sys"]]


# ---------------------------------------------------------------------------
# SANDBOX-PACKAGE-IMPORTS
# ---------------------------------------------------------------------------

PRICING = """
from .rates import FEE_PERCENT
from shop import rates
from . import rates as again


def with_fee(amount: int) -> list:
    fee = 0
    for _ in range(FEE_PERCENT):
        fee += amount
    import sys
    return [
        amount + fee // 100,
        rates is again,
        rates.counted(),
        __package__,
        __spec__.name,
        sys.path[0] == ROOT,
    ]
"""


def make_shop(root: Path) -> Path:
    """``root/shop`` with ``__init__``, ``rates`` and ``pricing`` (relative imports)."""
    shop = root / "shop"
    shop.mkdir(parents=True)
    (shop / "__init__.py").write_text("PACKAGE_LOADED = True\n", encoding="utf-8")
    (shop / "rates.py").write_text(
        "FEE_PERCENT = 2\nCALLS = []\n\ndef counted():\n    CALLS.append(1)\n    return len(CALLS)\n",
        encoding="utf-8",
    )
    pricing = shop / "pricing.py"
    pricing.write_text(textwrap.dedent(PRICING).replace("ROOT", repr(str(root))), encoding="utf-8")
    return pricing


def test_a_module_inside_a_package_loads_like_python_dash_m_from_the_package_root(
    tmp_path: Path,
) -> None:
    pricing = make_shop(tmp_path / "project")
    source = pricing.read_text(encoding="utf-8")
    inputs: list[dict[str, JsonValue]] = [{"amount": 0}, {"amount": 100}, {"amount": 10000}]
    original, mutant = run(
        make_job(source, "with_fee", inputs, module_path=pricing),
        make_job(
            source.replace("fee += amount", "fee += amount + 1"),
            "with_fee",
            inputs,
            module_path=pricing,
        ),
    )
    expected_tail = [True, "shop", "shop.pricing", True]
    assert ok_values(original) == [
        [0, *expected_tail[:1], 1, *expected_tail[1:]],
        [102, *expected_tail[:1], 2, *expected_tail[1:]],
        [10200, *expected_tail[:1], 3, *expected_tail[1:]],
    ]
    # The mutant job loads the same way and imports the package afresh (rates.CALLS restarts).
    assert ok_values(mutant) == [
        [0, *expected_tail[:1], 1, *expected_tail[1:]],
        [102, *expected_tail[:1], 2, *expected_tail[1:]],
        [10200, *expected_tail[:1], 3, *expected_tail[1:]],
    ]


def test_python_dash_m_agrees_with_the_sandbox_on_a_package_module(tmp_path: Path) -> None:
    root = tmp_path / "project"
    pricing = make_shop(root)
    probe = root / "probe.py"
    probe.write_text(
        "import json, runpy, sys\n"
        "namespace = runpy.run_module('shop.pricing', run_name='probe_target')\n"
        "print(json.dumps([namespace['with_fee'](amount=a)[0] for a in (0, 1, 100, 10000)]))\n",
        encoding="utf-8",
    )
    truth = subprocess.run(
        [sys.executable, "-B", str(probe)],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    ).stdout
    source = pricing.read_text(encoding="utf-8")
    [outcomes] = run(
        make_job(
            source, "with_fee", [{"amount": a} for a in (0, 1, 100, 10000)], module_path=pricing
        )
    )
    assert json.loads(truth) == [0, 1, 102, 10200]
    assert [row[0] for row in ok_values(outcomes) if isinstance(row, list)] == [0, 1, 102, 10200]


def test_nested_packages_and_package_init_modules(tmp_path: Path) -> None:
    root = tmp_path / "root"
    inner = root / "outer" / "inner"
    inner.mkdir(parents=True)
    (root / "outer" / "__init__.py").write_text("BASE = 40\n", encoding="utf-8")
    (root / "outer" / "consts.py").write_text("STEP = 2\n", encoding="utf-8")
    init_source = "from .. import BASE\n\ndef total(x: int) -> int:\n    return BASE + x\n"
    (inner / "__init__.py").write_text(init_source, encoding="utf-8")
    deep_source = (
        "from ..consts import STEP\nfrom . import total\nfrom outer.inner import total as same\n\n"
        "def step(x: int) -> list:\n    return [total(x) + STEP, total is same, __package__]\n"
    )
    (inner / "deep.py").write_text(deep_source, encoding="utf-8")
    init, deep = run(
        make_job(init_source, "total", [{"x": 2}], module_path=inner / "__init__.py"),
        make_job(deep_source, "step", [{"x": 1}], module_path=inner / "deep.py"),
    )
    assert ok_values(init) == [42]
    assert ok_values(deep) == [[43, True, "outer.inner"]]


def test_a_package_module_also_imports_its_siblings_by_bare_name_as_a_script_does(
    tmp_path: Path,
) -> None:
    """REG-PKG-BARE-SIBLING-IMPORT: ``import rates`` in ``shop/bare.py`` works with
    ``python shop/bare.py`` (the script's directory is ``sys.path[0]``), so it works in the
    sandbox too, next to the package imports of ``python -m shop.bare``."""
    root = tmp_path / "project"
    pricing = make_shop(root)
    source = (
        (
            "import rates\nfrom . import rates as packaged\n\n"
            "def f() -> list:\n"
            "    import sys\n"
            "    return [rates.FEE_PERCENT, packaged.FEE_PERCENT, rates is packaged,"
            " sys.path[:2] == [ROOT, SHOP]]\n"
        )
        .replace("ROOT", repr(str(root)))
        .replace("SHOP", repr(str(pricing.parent)))
    )
    bare = pricing.parent / "bare.py"
    bare.write_text(source, encoding="utf-8")
    [outcomes] = run(make_job(source, "f", [{}], module_path=bare))
    # Two module objects, as in Python when one file is reachable under two names.
    assert ok_values(outcomes) == [[2, 2, False, True]]
    truth = subprocess.run(
        [sys.executable, "-B", "-c", "import rates; print(rates.FEE_PERCENT)"],
        cwd=pricing.parent,
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    ).stdout
    assert truth.strip() == "2"


def test_the_package_root_comes_before_the_module_directory(tmp_path: Path) -> None:
    """Where both define a top-level ``rates``, ``python -m shop.bare``'s reading wins."""
    root = tmp_path / "project"
    pricing = make_shop(root)
    (root / "rates.py").write_text("FEE_PERCENT = 7\n", encoding="utf-8")
    source = "import rates\n\ndef f() -> int:\n    return rates.FEE_PERCENT\n"
    [outcomes] = run(make_job(source, "f", [{}], module_path=pricing.parent / "bare.py"))
    assert ok_values(outcomes) == [7]


def test_bare_sibling_modules_of_a_package_module_are_imported_afresh_for_every_job(
    tmp_path: Path,
) -> None:
    """State a bare sibling keeps (``rates.CALLS``) must not leak from the original into a
    mutant's job: siblings found through the module's own directory are unloaded too."""
    pricing = make_shop(tmp_path / "project")
    source = "import rates\n\ndef f() -> int:\n    return rates.counted()\n"
    module_path = pricing.parent / "bare.py"
    first, second = run(
        make_job(source, "f", [{}, {}], module_path=module_path),
        make_job(source, "f", [{}, {}], module_path=module_path),
    )
    assert ok_values(first) == [1, 2]
    assert ok_values(second) == [1, 2]


def test_a_directory_that_is_not_an_importable_package_is_a_plain_directory(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "not-a-package"
    directory.mkdir()
    (directory / "__init__.py").write_text("", encoding="utf-8")
    (directory / "helper.py").write_text("VALUE = 5\n", encoding="utf-8")
    source = "import helper\n\ndef f() -> list:\n    return [helper.VALUE, __package__]\n"
    [outcomes] = run(make_job(source, "f", [{}], module_path=directory / "main.py"))
    assert ok_values(outcomes) == [[5, ""]]


def test_module_layout_finds_the_package_root(tmp_path: Path) -> None:
    pricing = make_shop(tmp_path / "project")
    shop = str(pricing.parent)
    root = str(tmp_path / "project")
    assert module_layout(str(pricing), "/scratch") == ModuleLayout(
        root, shop, "pricing.py", "shop.pricing", "shop"
    )
    assert module_layout(str(pricing.parent / "__init__.py"), "/scratch") == ModuleLayout(
        root, shop, "__init__.py", "shop", "shop", is_package=True
    )
    plain = tmp_path / "plain.py"
    assert module_layout(str(plain), "/scratch") == ModuleLayout(
        str(tmp_path), str(tmp_path), "plain.py"
    )
    assert module_layout(str(tmp_path / "script"), "/scratch").file_name == "module.py"
    assert module_layout(None, "/scratch") == ModuleLayout("/scratch", "/scratch", "module.py")


def test_installed_modules_are_shared_between_jobs_of_an_installed_import_root() -> None:
    """A site-packages import root is not unloaded between jobs (C extensions live there)."""
    import site

    module_path = Path(site.getsitepackages()[0]) / "custodes_probe_not_a_real_file.py"
    source = """
    import annotated_types

    def mark() -> bool:
        seen = getattr(annotated_types, "_custodes_probe", False)
        annotated_types._custodes_probe = True
        return seen
    """
    first, second = run(
        make_job(source, "mark", [{}], module_path=module_path),
        make_job(source, "mark", [{}], module_path=module_path),
    )
    assert ok_values(first) == [False]
    assert ok_values(second) == [True]


def test_the_worker_does_not_import_importlib_metadata_on_its_own() -> None:
    """REG-AUDIT-SLOWDOWN: `importlib.invalidate_caches()` imports `importlib.metadata`
    (about 45 ms, a third of the life of a worker that runs one quick job) only to
    clear a cache that is empty until that module is used."""
    source = "import sys\n\ndef f() -> bool:\n    return 'importlib.metadata' in sys.modules\n"
    first, second = run(make_job(source, "f", [{}]), make_job(source, "f", [{}]))
    assert ok_values(first) == [False]
    assert ok_values(second) == [False]


CREATES_A_SIBLING = """
import os
import helper
{extra}

def create() -> int:
    here = os.path.dirname(os.path.abspath(helper.__file__))
    before = os.stat(here)
    with open(os.path.join(here, "late.py"), "w", encoding="utf-8") as handle:
        handle.write("VALUE = 11\\n")
    # Keep the directory's timestamps: only invalidated import caches see the file.
    os.utime(here, ns=(before.st_atime_ns, before.st_mtime_ns))
    return helper.VALUE
"""


@pytest.mark.parametrize("extra", ["", "import importlib.metadata"], ids=["plain", "metadata"])
def test_import_caches_are_invalidated_between_jobs(tmp_path: Path, extra: str) -> None:
    """A module that a job creates is importable by the next job of the same worker,
    whether or not user code imported `importlib.metadata`."""
    (tmp_path / "helper.py").write_text("VALUE = 5\n", encoding="utf-8")
    first, second = run(
        make_job(
            CREATES_A_SIBLING.format(extra=extra), "create", [{}], module_path=tmp_path / "a.py"
        ),
        make_job(
            "import late\n\ndef f() -> int:\n    return late.VALUE\n",
            "f",
            [{}],
            module_path=tmp_path / "b.py",
        ),
    )
    assert ok_values(first) == [5]
    assert ok_values(second) == [11]


# ---------------------------------------------------------------------------
# WORKER-PATCHABLE-GLOBALS
# ---------------------------------------------------------------------------

PATCHING_LIBRARIES_SOURCE = """
import faulthandler
import functools
import importlib
import json
import os
import random
import sys
import time

json.dumps = functools.partial(json.dumps, indent=2)


def patch(x: int) -> list:
    json.dumps = lambda *args, **kwargs: "PWNED"
    json.JSONEncoder.encode = lambda self, o: "PWNED"
    json.JSONEncoder.iterencode = lambda self, o, _one_shot=False: iter(["PWNED"])
    os.path.join = lambda *parts: "/nonexistent"
    os.makedirs = None
    os.chdir = None
    time.monotonic = lambda: 0.0
    random.seed = None
    importlib.invalidate_caches = None
    sys.setrecursionlimit = None
    faulthandler.dump_traceback_later = None
    return [x + 1, "text", [x, 2.5, None, True]]
"""

PATCHING_BUILTINS_SOURCE = """
import builtins


def patch(x: int) -> list:
    result = [x + 1, "text", [x, 2.5, None, True], 10 ** 700]
    builtins.int = str
    builtins.float = str
    builtins.str = int
    builtins.list = tuple
    builtins.type = lambda *args: int
    builtins.len = lambda *args: 0
    builtins.isinstance = lambda *args: False
    builtins.issubclass = lambda *args: False
    builtins.hex = None
    builtins.open = None
    return result
"""


def test_monkeypatching_the_standard_library_cannot_break_the_worker() -> None:
    """Patches persist into the next job of the worker; its own machinery must not use them."""
    patched, after = run(
        make_job(PATCHING_LIBRARIES_SOURCE, "patch", [{"x": 1}, {"x": 2}]),
        make_job("def g(x):\n    return [x, -x]\n", "g", [{"x": 10**700}, {"x": 3}]),
    )
    assert ok_values(patched) == [
        [2, "text", [1, 2.5, None, True]],
        [3, "text", [2, 2.5, None, True]],
    ]
    assert ok_values(after) == [[10**700, -(10**700)], [3, -3]]


def test_monkeypatching_builtins_cannot_break_the_serialisation_of_results() -> None:
    [patched] = run(make_job(PATCHING_BUILTINS_SOURCE, "patch", [{"x": 1}, {"x": 2}]))
    assert ok_values(patched) == [
        [2, "text", [1, 2.5, None, True], 10**700],
        [3, "text", [2, 2.5, None, True], 10**700],
    ]


def test_the_reported_builtins_patch_breaks_neither_its_calls_nor_the_next_job() -> None:
    """``builtins.int = str`` once made correct calls fail ("unserialisable return type int",
    then a bare ``TypeError`` from ``signal.signal``) and the next job's ``random.seed``."""
    source = """
    import builtins

    def f(x: int) -> int:
        builtins.len = lambda *args: 0
        builtins.int = str
        return x + 1
    """
    patched, after = run(
        make_job(source, "f", [{"x": 1}, {"x": 2}]),
        make_job(
            "import random\ndef g(x):\n    return [x + 1, random.random()]\n", "g", [{"x": 1}]
        ),
    )
    assert ok_values(patched) == [2, 3]
    assert ok_values(after) == [[2, FIRST_RANDOM_AFTER_SEED_0]]


def test_patched_timer_functions_do_not_disable_the_per_call_time_limit() -> None:
    source = """
    import signal

    signal.setitimer = lambda *args: (0.0, 0.0)
    signal.signal = lambda *args: None

    def spin(x: int) -> int:
        while x < 0:
            pass
        return x
    """
    [outcomes] = run(make_job(source, "spin", [{"x": -1}, {"x": 4}]))
    assert outcomes[0].status == "timeout"
    assert outcomes[0].error == "call did not finish within 1 s"
    assert outcomes[1] == ExecOutcome(status="ok", value=4)


def test_the_recursion_limit_of_user_code_does_not_limit_the_worker() -> None:
    source = """
    import sys

    sys.setrecursionlimit(LIMIT)

    def nest(xs: list, depth: int) -> list:
        for _ in range(depth):
            xs = [xs]
        return [xs, sys.getrecursionlimit()]

    def raise_limit() -> int:
        sys.setrecursionlimit(5000)
        return sys.getrecursionlimit()

    def limit() -> int:
        return sys.getrecursionlimit()
    """
    deep: JsonValue = [1]
    for _ in range(90):
        deep = [deep]
    expected: JsonValue = deep
    for _ in range(5):
        expected = [expected]
    low, raised, fresh = run(
        make_job(
            source.replace("LIMIT", "45"),
            "nest",
            [{"xs": deep, "depth": 5}, {"xs": [], "depth": 0}],
        ),
        make_job(source.replace("LIMIT", "1000"), "raise_limit", [{}]),
        make_job(source.replace("sys.setrecursionlimit(LIMIT)", ""), "limit", [{}]),
    )
    # The user's limit holds for every call of its job ...
    assert ok_values(low) == [[expected, 45], [[], 45]]
    assert ok_values(raised) == [5000]
    # ... and the next job starts from the worker's own limit.
    assert ok_values(fresh) == [1000]


# ---------------------------------------------------------------------------
# CONFIG-UNBOUNDED-EXEC-TIMEOUTS
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["exec_timeout_s", "exec_total_timeout_s"])
@pytest.mark.parametrize("value", [math.inf, math.nan, MAX_EXEC_TIMEOUT_S * 2, 1e10, 1e300])
def test_execution_time_limits_must_be_finite_and_bounded(field: str, value: float) -> None:
    with pytest.raises(ValidationError, match=field):
        AuditConfig(**{field: value})


def test_the_memory_limit_is_bounded() -> None:
    AuditConfig(exec_memory_mb=MAX_EXEC_MEMORY_MB)
    with pytest.raises(ValidationError, match="exec_memory_mb"):
        AuditConfig(exec_memory_mb=MAX_EXEC_MEMORY_MB + 1)


def test_the_largest_accepted_limits_work() -> None:
    config = AuditConfig(
        exec_timeout_s=MAX_EXEC_TIMEOUT_S,
        exec_total_timeout_s=MAX_EXEC_TIMEOUT_S,
        exec_memory_mb=MAX_EXEC_MEMORY_MB,
    )
    [outcomes] = run(make_job("def f(x):\n    return x + 1\n", "f", [{"x": 1}]), config=config)
    assert ok_values(outcomes) == [2]
    assert os.path.exists(sys.executable)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("exec_timeout_s", math.inf),
        ("exec_total_timeout_s", math.inf),
        ("exec_total_timeout_s", math.nan),
        ("exec_timeout_s", 1e10),
        ("exec_memory_mb", 10**13),
    ],
)
def test_limits_that_bypassed_validation_raise_execution_error(field: str, value: float) -> None:
    """``model_copy(update=...)`` does not validate; the executor must still not overflow."""
    config = CONFIG.model_copy(update={field: value})
    with pytest.raises(ExecutionError, match=field):
        run(make_job("def f(x):\n    return x + 1\n", "f", [{"x": 1}]), config=config)
