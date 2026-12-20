"""Tests for sandboxed execution (:mod:`custodes.runtime`).

Everything runs real worker processes (``python -m custodes.runtime.worker``);
nothing is mocked.  Covered: the port and models, the wire codec, every
allowed return type, strict serialisation, exception rendering, per-call and
module-load timeouts, memory exhaustion, crashing workers (``os._exit``,
segfault, SIGKILL) with retry isolation, uninterruptible calls ended by the
watchdog, the wall-clock limit, stdout/stderr noise (including raw writes to
file descriptor 1), import-time side effects and import errors, the
``__main__`` guard, sibling-module imports via ``module_path``, determinism and
batch throughput.

Most behaviours share one worker run (the ``batch`` fixture) so the file stays
fast; crash and limit tests need their own runs.
"""

from __future__ import annotations

import enum
import json
import math
import os
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from pydantic import JsonValue, ValidationError

import custodes.runtime
from custodes.config import AuditConfig
from custodes.errors import ExecutionError
from custodes.runtime import ExecOutcome, ExecutionJob, FunctionExecutor, SubprocessExecutor
from custodes.runtime.base import NOT_RUN_PREFIX, is_not_run
from custodes.runtime.sandbox import (
    _read_output,
    _read_progress,
    _wait_for_exit,
    module_load_timeout,
)
from custodes.runtime.worker import (
    MAX_RESULT_DEPTH,
    MAX_RESULT_ITEMS,
    TARGET_MODULE_NAME,
    UnserialisableValueError,
    decode_value,
    describe_exception,
    encode_value,
)
from custodes.runtime.worker import NOT_RUN_PREFIX as WORKER_NOT_RUN_PREFIX

CONFIG = AuditConfig(exec_timeout_s=0.5, exec_total_timeout_s=60.0)
"""Short per-call limit so timeout tests are quick; generous wall clock."""

FIRST_RANDOM_AFTER_SEED_0 = 0.8444218515250481
"""``random.seed(0); random.random()`` -- the worker seeds ``random`` per module load."""


def make_job(
    source: str,
    function: str,
    inputs: list[dict[str, JsonValue]],
    *,
    module_path: str | None = None,
) -> ExecutionJob:
    return ExecutionJob(
        module_source=textwrap.dedent(source),
        function_name=function,
        inputs=inputs,
        module_path=module_path,
    )


@pytest.fixture(scope="module")
def executor() -> SubprocessExecutor:
    return SubprocessExecutor(CONFIG)


def ok_values(outcomes: list[ExecOutcome]) -> list[JsonValue]:
    assert all(o.status == "ok" for o in outcomes), outcomes
    assert all(o.error is None for o in outcomes)
    return [o.value for o in outcomes]


def errors(outcomes: list[ExecOutcome]) -> list[str | None]:
    assert all(o.status == "error" for o in outcomes), outcomes
    assert all(o.value is None for o in outcomes)
    return [o.error for o in outcomes]


# ---------------------------------------------------------------------------
# Port, models and package
# ---------------------------------------------------------------------------


def test_subprocess_executor_implements_the_port() -> None:
    assert isinstance(SubprocessExecutor(CONFIG), FunctionExecutor)
    assert SubprocessExecutor(CONFIG).config is CONFIG


def test_models_are_frozen_and_strict() -> None:
    outcome = ExecOutcome(status="ok", value=[1, 2.5, "x", None, True])
    with pytest.raises(ValidationError):
        outcome.status = "error"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        ExecOutcome(status="crashed")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        ExecOutcome(status="ok", extra=1)  # type: ignore[call-arg]
    job = make_job("def f(x): return x", "f", [{"x": [1, 2]}])
    with pytest.raises(ValidationError):
        job.function_name = "g"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        ExecutionJob(module_source="", function_name="", inputs=[])
    assert ExecOutcome(status="timeout").value is None


def test_package_exports_are_lazy_and_complete() -> None:
    assert custodes.runtime.SubprocessExecutor is SubprocessExecutor
    assert set(custodes.runtime.__all__) == {
        "ExecOutcome",
        "ExecutionJob",
        "FunctionExecutor",
        "SubprocessExecutor",
    }
    with pytest.raises(AttributeError, match="no attribute 'missing'"):
        _ = custodes.runtime.missing


def test_worker_module_imports_neither_pydantic_nor_z3() -> None:
    script = (
        "import sys, custodes.runtime.worker\n"
        "print(sorted(m for m in ('pydantic', 'z3') if m in sys.modules))"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True, timeout=60
    )
    assert completed.stdout.strip() == "[]"


def test_worker_rejects_a_request_of_another_protocol() -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "custodes.runtime.worker"],
        input=json.dumps({"protocol": 999}),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 2
    assert "expected a protocol 1 request" in completed.stderr
    assert completed.stdout == ""


def test_module_load_timeout_scales_with_the_call_limit_and_is_capped() -> None:
    assert module_load_timeout(AuditConfig()) == 20.0
    assert module_load_timeout(AuditConfig(exec_timeout_s=0.1)) == 5.0
    assert module_load_timeout(AuditConfig(exec_timeout_s=2.0, exec_total_timeout_s=3.0)) == 3.0


# ---------------------------------------------------------------------------
# Wire codec and exception rendering (no subprocess)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        None,
        True,
        False,
        0,
        -7,
        2**63,
        10**5000,
        -(10**5000),
        1.5,
        -0.0,
        math.inf,
        -math.inf,
        "",
        "naïve ☃ \U0002ffff",
        "\ud800",
        [],
        [1, [2, [3.0, "x", None, True, [10**900]]]],
        {"b": [1, {"c": 10**700}], "a": None},
    ],
    ids=lambda value: type(value).__name__,
)
def test_wire_codec_round_trips_through_json(value: object) -> None:
    text = json.dumps(encode_value(value), allow_nan=True)
    decoded = decode_value(json.loads(text))
    assert decoded == value
    assert type(decoded) is type(value)
    if isinstance(value, float):
        assert math.copysign(1.0, decoded) == math.copysign(1.0, value)


def test_wire_codec_round_trips_nan() -> None:
    decoded = decode_value(json.loads(json.dumps(encode_value(math.nan), allow_nan=True)))
    assert isinstance(decoded, float)
    assert math.isnan(decoded)


def test_decoded_values_are_fresh_objects() -> None:
    wire = encode_value({"xs": [1, [2]]})
    first, second = decode_value(wire), decode_value(wire)
    first["xs"][1].append(3)
    assert second == {"xs": [1, [2]]}


def test_decode_rejects_unknown_objects() -> None:
    with pytest.raises(ValueError, match="malformed wire value"):
        decode_value({"$set": [1]})


class Level(enum.IntEnum):
    HIGH = 5


class Meters(float):
    def __float__(self) -> float:
        return -1.0


class Shouty(str):
    def __str__(self) -> str:
        return "OVERRIDDEN"


class Sneaky(list[int]):
    def __iter__(self):  # type: ignore[no-untyped-def]
        yield 99


def test_encode_normalises_builtin_subclasses_without_calling_user_code() -> None:
    assert encode_value(Level.HIGH) == 5
    assert type(encode_value(Level.HIGH)) is int
    assert encode_value(Meters(2.5)) == 2.5
    assert type(encode_value(Meters(2.5))) is float
    assert encode_value(Shouty("quiet")) == "quiet"
    assert type(encode_value(Shouty("quiet"))) is str
    assert encode_value(Sneaky([1, 2])) == [1, 2]


@pytest.mark.parametrize(
    ("value", "type_name"),
    [
        ((1, 2), "tuple"),
        ({1}, "set"),
        (frozenset(), "frozenset"),
        (b"x", "bytes"),
        (object(), "object"),
        (1 + 2j, "complex"),
        ([1, [2, (3,)]], "tuple"),
    ],
)
def test_encode_rejects_unserialisable_types(value: object, type_name: str) -> None:
    with pytest.raises(UnserialisableValueError) as caught:
        encode_value(value)
    assert str(caught.value) == f"unserialisable return type {type_name}"


def test_encode_rejects_dicts_when_not_allowed() -> None:
    with pytest.raises(UnserialisableValueError, match="unserialisable return type dict"):
        encode_value({"a": 1}, allow_dicts=False)
    with pytest.raises(UnserialisableValueError, match="dict key type int"):
        encode_value({1: 1})


def test_encode_enforces_depth_and_size_limits() -> None:
    nested: list[object] = []
    for _ in range(MAX_RESULT_DEPTH - 1):
        nested = [nested]
    assert decode_value(encode_value(nested)) == nested
    with pytest.raises(UnserialisableValueError, match="nested deeper than 100"):
        encode_value([nested])
    cyclic: list[object] = []
    cyclic.append(cyclic)
    with pytest.raises(UnserialisableValueError, match="nested deeper than 100"):
        encode_value(cyclic)
    big = [0] * (MAX_RESULT_ITEMS + 1)
    assert len(encode_value(big)) == MAX_RESULT_ITEMS + 1
    with pytest.raises(UnserialisableValueError, match="more than 1000000 list elements"):
        encode_value(big, limit_size=True)
    with pytest.raises(UnserialisableValueError, match="characters of text"):
        encode_value(["a" * 9_000_000, "b" * 9_000_000], limit_size=True)


class UnprintableError(Exception):
    def __str__(self) -> str:
        raise RuntimeError("no")


def test_describe_exception_formats() -> None:
    assert describe_exception(ValueError("bad value")) == "ValueError: bad value"
    assert describe_exception(ValueError()) == "ValueError"
    assert describe_exception(KeyError("k")) == "KeyError: 'k'"
    assert describe_exception(UnprintableError()) == (
        "UnprintableError: <exception message could not be rendered>"
    )
    long = describe_exception(ValueError("x" * 5000))
    assert long.startswith("ValueError: xxx")
    assert long.endswith("...")
    assert len(long) < 2100


# ---------------------------------------------------------------------------
# One shared worker run for ordinary behaviour
# ---------------------------------------------------------------------------

TYPES_SOURCE = """
import math

VALUES = {
    "none": None, "true": True, "false": False, "zero": 0, "negative": -12,
    "huge": 10 ** 5000, "float": 2.5, "negzero": -0.0, "inf": math.inf, "ninf": -math.inf,
    "nan": math.nan, "empty": "", "unicode": "naïve ☃", "surrogate": "\\ud800",
    "nil": [], "nested": [1, [2.5, ["x", None, True]], []],
}

def value(kind: str):
    return VALUES[kind]
"""

TYPE_KINDS = [
    "none",
    "true",
    "false",
    "zero",
    "negative",
    "huge",
    "float",
    "negzero",
    "inf",
    "ninf",
    "nan",
    "empty",
    "unicode",
    "surrogate",
    "nil",
    "nested",
]

EXCEPTIONS_SOURCE = """
import sys

class Boom(Exception):
    pass

def recurse(n):
    return recurse(n + 1)

def fail(kind: str):
    if kind == "zero":
        return 1 / 0
    if kind == "value":
        raise ValueError("bad value")
    if kind == "bare":
        raise ValueError
    if kind == "custom":
        raise Boom("custom failure")
    if kind == "key":
        return {}["k"]
    if kind == "exit3":
        sys.exit(3)
    if kind == "exit":
        sys.exit()
    if kind == "interrupt":
        raise KeyboardInterrupt
    if kind == "recursion":
        return recurse(0)
    if kind == "assert":
        assert kind == "never"
    if kind == "stdin":
        return input()
    if kind == "memory":
        raise MemoryError
    return "fine"
"""

UNSERIALISABLE_SOURCE = """
import enum
from decimal import Decimal

class Level(enum.IntEnum):
    HIGH = 5

def give(kind: str):
    if kind == "tuple":
        return (1, 2)
    if kind == "dict":
        return {"a": 1}
    if kind == "set":
        return {1}
    if kind == "object":
        return object()
    if kind == "generator":
        return (i for i in range(3))
    if kind == "bytes":
        return b"x"
    if kind == "inner":
        return [1, [2, (3,)]]
    if kind == "decimal":
        return Decimal("1.5")
    if kind == "cycle":
        xs = []
        xs.append(xs)
        return xs
    if kind == "enum":
        return Level.HIGH
    return None
"""

NOISE_SOURCE = """
import os
import sys

print("printed at import")
sys.stderr.write("stderr at import\\n")
os.write(1, b"raw fd 1 noise at import\\n")

def noisy(x: int) -> int:
    print("printed in call", x)
    print("to the real stdout", file=sys.__stdout__, flush=True)
    sys.__stderr__.write("to the real stderr\\n")
    os.write(1, b'{"t":"job","job":0,"outcomes":[]}\\n')
    os.write(2, b"raw fd 2 noise\\n")
    os.system("echo noise from a child process")
    sys.stdout = None
    return x * 2
"""

MAIN_GUARD_SOURCE = """
import os

def name() -> str:
    return __name__

if __name__ == "__main__":
    os._exit(42)
"""

STATE_SOURCE = """
CALLS = []

def count(x: int) -> int:
    CALLS.append(x)
    return len(CALLS)
"""

MISC_SOURCE = """
import random

def grow(xs: list[int]) -> list[int]:
    xs.append(0)
    return xs

def keys(d) -> list[str]:
    return sorted(d)

def bits(n: int) -> int:
    return n.bit_length()

def recurse_or_return(n: int) -> int:
    return recurse_or_return(n + 1) if n >= 0 else n

def draw(k: int) -> float:
    return random.random()

def only_positional(x, /):
    return x

NOT_A_FUNCTION = 3
"""

POLLUTER_SOURCE = """
import os
import sys

sys.setrecursionlimit(60)
os.chdir("/")
sys.path.insert(0, "/nonexistent-polluted-entry")

def nothing() -> None:
    return None
"""

OBSERVER_SOURCE = """
import os
import sys

def observe() -> list:
    return [sys.getrecursionlimit(), os.getcwd(), "/nonexistent-polluted-entry" in sys.path]
"""

BATCH: dict[str, ExecutionJob] = {
    "types": make_job(TYPES_SOURCE, "value", [{"kind": k} for k in TYPE_KINDS]),
    "exceptions": make_job(
        EXCEPTIONS_SOURCE,
        "fail",
        [
            {"kind": k}
            for k in [
                "zero",
                "value",
                "bare",
                "custom",
                "key",
                "exit3",
                "exit",
                "interrupt",
                "recursion",
                "assert",
                "stdin",
                "memory",
                "ok",
            ]
        ],
    ),
    "unserialisable": make_job(
        UNSERIALISABLE_SOURCE,
        "give",
        [
            {"kind": k}
            for k in [
                "tuple",
                "dict",
                "set",
                "object",
                "generator",
                "bytes",
                "inner",
                "decimal",
                "cycle",
                "enum",
                "none",
            ]
        ],
    ),
    "noise": make_job(NOISE_SOURCE, "noisy", [{"x": 1}, {"x": 2}]),
    "main_guard": make_job(MAIN_GUARD_SOURCE, "name", [{}]),
    "state_a": make_job(STATE_SOURCE, "count", [{"x": 1}, {"x": 1}, {"x": 1}]),
    "state_b": make_job(STATE_SOURCE, "count", [{"x": 1}, {"x": 1}]),
    "import_raises": make_job(
        "raise RuntimeError('broken at import')\ndef f(x): return x", "f", [{"x": 1}, {"x": 2}]
    ),
    "syntax_error": make_job("def f(x) return x", "f", [{"x": 1}]),
    "missing_module": make_job("import no_such_module_xyz\ndef f(): return 1", "f", [{}]),
    "import_exits": make_job("import sys\nsys.exit('no')\ndef f(): return 1", "f", [{}]),
    "missing_function": make_job(MISC_SOURCE, "nope", [{}, {}]),
    "not_callable": make_job(MISC_SOURCE, "NOT_A_FUNCTION", [{}]),
    "unencodable_source": make_job("X = '\ud800'\ndef f(): return 1", "f", [{}]),
    "grow": make_job(MISC_SOURCE, "grow", [{"xs": [1, 2]}, {"xs": [1, 2]}]),
    "keys": make_job(MISC_SOURCE, "keys", [{"d": {"b": 1, "a": [2]}}]),
    "bits": make_job(MISC_SOURCE, "bits", [{"n": 10**1000}, {"n": -(2**4000)}, {"n": 5}]),
    "recursion": make_job(MISC_SOURCE, "recurse_or_return", [{"n": 0}, {"n": -5}]),
    "random": make_job(MISC_SOURCE, "draw", [{"k": 0}, {"k": 1}]),
    "bad_arguments": make_job(
        MISC_SOURCE, "only_positional", [{"x": 1}, {"y": 2}], module_path=None
    ),
    "no_inputs": make_job(MISC_SOURCE, "grow", []),
    "polluter": make_job(POLLUTER_SOURCE, "nothing", [{}]),
    "observer": make_job(OBSERVER_SOURCE, "observe", [{}]),
}


@pytest.fixture(scope="module")
def batch(executor: SubprocessExecutor) -> dict[str, list[ExecOutcome]]:
    names = list(BATCH)
    results = executor.run([BATCH[name] for name in names])
    assert len(results) == len(names)
    for name, outcomes in zip(names, results, strict=True):
        assert len(outcomes) == len(BATCH[name].inputs), name
    return dict(zip(names, results, strict=True))


def test_every_allowed_return_type_round_trips(batch: dict[str, list[ExecOutcome]]) -> None:
    got = dict(zip(TYPE_KINDS, ok_values(batch["types"]), strict=True))
    assert got["none"] is None
    assert got["true"] is True
    assert got["false"] is False
    assert got["zero"] == 0
    assert type(got["zero"]) is int
    assert got["negative"] == -12
    assert got["huge"] == 10**5000
    assert got["float"] == 2.5
    assert type(got["float"]) is float
    assert got["negzero"] == 0.0
    assert isinstance(got["negzero"], float)
    assert math.copysign(1.0, got["negzero"]) == -1.0
    assert got["inf"] == math.inf
    assert got["ninf"] == -math.inf
    assert isinstance(got["nan"], float)
    assert math.isnan(got["nan"])
    assert got["empty"] == ""
    assert got["unicode"] == "naïve ☃"
    assert got["surrogate"] == "\ud800"
    assert got["nil"] == []
    assert got["nested"] == [1, [2.5, ["x", None, True]], []]


def test_exceptions_become_errors_with_type_and_message(
    batch: dict[str, list[ExecOutcome]],
) -> None:
    outcomes = batch["exceptions"]
    assert outcomes[-1] == ExecOutcome(status="ok", value="fine")
    messages = errors(outcomes[:-1])
    assert messages[:8] == [
        "ZeroDivisionError: division by zero",
        "ValueError: bad value",
        "ValueError",
        "Boom: custom failure",
        "KeyError: 'k'",
        "SystemExit: 3",
        "SystemExit",
        "KeyboardInterrupt",
    ]
    assert messages[8] is not None
    assert messages[8].startswith("RecursionError: maximum recursion depth exceeded")
    assert messages[9:] == ["AssertionError", "EOFError: EOF when reading a line", "MemoryError"]


def test_return_values_are_serialised_strictly(batch: dict[str, list[ExecOutcome]]) -> None:
    outcomes = batch["unserialisable"]
    assert errors(outcomes[:9]) == [
        "unserialisable return type tuple",
        "unserialisable return type dict",
        "unserialisable return type set",
        "unserialisable return type object",
        "unserialisable return type generator",
        "unserialisable return type bytes",
        "unserialisable return type tuple",
        "unserialisable return type Decimal",
        "unserialisable return value: lists nested deeper than 100 levels",
    ]
    assert ok_values(outcomes[9:]) == [5, None]
    assert type(outcomes[9].value) is int


def test_output_of_user_code_is_discarded_and_cannot_corrupt_the_protocol(
    batch: dict[str, list[ExecOutcome]],
) -> None:
    assert ok_values(batch["noise"]) == [2, 4]


def test_main_guard_does_not_run_and_module_name_is_the_target_name(
    batch: dict[str, list[ExecOutcome]],
) -> None:
    assert ok_values(batch["main_guard"]) == [TARGET_MODULE_NAME]


def test_module_state_persists_across_inputs_but_not_across_jobs(
    batch: dict[str, list[ExecOutcome]],
) -> None:
    assert ok_values(batch["state_a"]) == [1, 2, 3]
    assert ok_values(batch["state_b"]) == [1, 2]


def test_import_failures_make_every_input_an_error(
    batch: dict[str, list[ExecOutcome]],
) -> None:
    assert errors(batch["import_raises"]) == ["import failed: RuntimeError: broken at import"] * 2
    [syntax] = errors(batch["syntax_error"])
    assert syntax is not None
    assert syntax.startswith("import failed: SyntaxError:")
    assert errors(batch["missing_module"]) == [
        "import failed: ModuleNotFoundError: No module named 'no_such_module_xyz'"
    ]
    assert errors(batch["import_exits"]) == ["import failed: SystemExit: no"]
    assert (
        errors(batch["missing_function"]) == ["function 'nope' is not defined at module level"] * 2
    )
    assert errors(batch["not_callable"]) == ["'NOT_A_FUNCTION' is not callable (it is a int)"]
    [unencodable] = errors(batch["unencodable_source"])
    assert unencodable is not None
    assert unencodable.startswith("import failed: UnicodeEncodeError:")


def test_each_call_gets_fresh_copies_of_its_inputs(batch: dict[str, list[ExecOutcome]]) -> None:
    assert ok_values(batch["grow"]) == [[1, 2, 0], [1, 2, 0]]
    assert BATCH["grow"].inputs == [{"xs": [1, 2]}, {"xs": [1, 2]}]


def test_dict_and_huge_int_inputs_arrive_as_python_values(
    batch: dict[str, list[ExecOutcome]],
) -> None:
    assert ok_values(batch["keys"]) == [["a", "b"]]
    assert ok_values(batch["bits"]) == [(10**1000).bit_length(), 4001, 3]


def test_recursion_error_does_not_affect_the_next_input(
    batch: dict[str, list[ExecOutcome]],
) -> None:
    first, second = batch["recursion"]
    assert first.status == "error"
    assert first.error is not None
    assert first.error.startswith("RecursionError")
    assert second == ExecOutcome(status="ok", value=-5)


def test_random_is_seeded_before_each_module_load(batch: dict[str, list[ExecOutcome]]) -> None:
    first, second = ok_values(batch["random"])
    assert first == FIRST_RANDOM_AFTER_SEED_0
    assert second != first


def test_calls_use_keyword_arguments(batch: dict[str, list[ExecOutcome]]) -> None:
    first, second = errors(batch["bad_arguments"])
    assert first is not None
    assert first.startswith("TypeError:")
    assert "positional-only" in first
    assert second is not None
    assert second.startswith("TypeError:")


def test_job_without_inputs_yields_no_outcomes(batch: dict[str, list[ExecOutcome]]) -> None:
    assert batch["no_inputs"] == []


def test_process_state_changed_by_a_job_is_reset_for_the_next(
    batch: dict[str, list[ExecOutcome]],
) -> None:
    assert ok_values(batch["polluter"]) == [None]
    [[recursion_limit, cwd, polluted]] = ok_values(batch["observer"])
    assert recursion_limit == 1000
    assert cwd != "/"
    assert polluted is False


def test_empty_job_list(executor: SubprocessExecutor) -> None:
    assert executor.run([]) == []
    assert executor.run([make_job("def f(): return 1", "f", [])]) == [[]]


# ---------------------------------------------------------------------------
# Time limits
# ---------------------------------------------------------------------------

LOOPS_SOURCE = """
import time

def loop_if_negative(x: int) -> int:
    if x < 0:
        while True:
            pass
    return x

def sleepy(x: int) -> int:
    time.sleep(100)
    return x

def stubborn(x: int) -> int:
    try:
        while True:
            pass
    except BaseException:
        return x
"""


def test_per_call_timeout_leaves_other_inputs_untouched(executor: SubprocessExecutor) -> None:
    start = time.monotonic()
    [outcomes] = executor.run(
        [make_job(LOOPS_SOURCE, "loop_if_negative", [{"x": v} for v in [1, -1, 2, -2, 3]])]
    )
    elapsed = time.monotonic() - start
    assert [o.status for o in outcomes] == ["ok", "timeout", "ok", "timeout", "ok"]
    assert [o.value for o in outcomes] == [1, None, 2, None, 3]
    assert outcomes[1].error == "call did not finish within 0.5 s"
    assert elapsed < 20


def test_blocking_sleep_and_swallowed_timeouts_are_timeouts(executor: SubprocessExecutor) -> None:
    sleepy, stubborn = executor.run(
        [
            make_job(LOOPS_SOURCE, "sleepy", [{"x": 1}]),
            make_job(LOOPS_SOURCE, "stubborn", [{"x": 1}, {"x": 2}]),
        ]
    )
    assert [o.status for o in sleepy] == ["timeout"]
    assert [o.status for o in stubborn] == ["timeout", "timeout"]


def test_module_code_that_never_finishes_is_an_import_failure(
    executor: SubprocessExecutor,
) -> None:
    looping, fine = executor.run(
        [
            make_job("while True:\n    pass\ndef f(x): return x", "f", [{"x": 1}, {"x": 2}]),
            make_job("def f(x): return x", "f", [{"x": 3}]),
        ]
    )
    limit = module_load_timeout(CONFIG)
    assert errors(looping) == [f"import failed: module code did not finish within {limit:g} s"] * 2
    assert ok_values(fine) == [3]


SWALLOW_FOREVER_SOURCE = """
def f(x: int) -> int:
    while True:
        try:
            while True:
                pass
        except BaseException:
            pass
"""


STALLED = "call did not finish within 0.5 s and could not be interrupted (the worker stalled)"


def test_calls_that_cannot_be_interrupted_are_ended_by_the_watchdog(tmp_path: Path) -> None:
    # F2 (adversarial review): a stall used to fail *every* input of the job with
    # "worker stalled", so a violation was reported on inputs that never stalled.
    # The stall is now a timeout of the input in flight; later inputs are resumed.
    marker = tmp_path / "loads.txt"
    stuck_in_c_source = f"""
    with open({str(marker)!r}, "a") as handle:
        handle.write("load\\n")

    def f(x: int) -> int:
        if x == 13:
            sum(range(10 ** 13))  # C code: SIGALRM cannot interrupt it
        return x
    """
    stuck_in_c, swallows_timeouts, after = SubprocessExecutor(CONFIG).run(
        [
            make_job(stuck_in_c_source, "f", [{"x": v} for v in [11, 12, 13, 14, 15]]),
            make_job(SWALLOW_FOREVER_SOURCE, "f", [{"x": 1}]),
            make_job("def g(x):\n    return x + 1", "g", [{"x": 1}]),
        ]
    )
    assert [o.status for o in stuck_in_c] == ["ok", "ok", "timeout", "ok", "ok"]
    assert [o.value for o in stuck_in_c] == [11, 12, None, 14, 15]
    assert stuck_in_c[2].error == STALLED
    # One worker up to the stall, one more for the inputs after it.
    assert marker.read_text().count("load") == 2
    # The repeated SIGALRM can land outside the user's `try` (an ordinary timeout)
    # before the watchdog ends the call; either way the call timed out.
    [swallowed] = swallows_timeouts
    assert swallowed.status == "timeout"
    assert swallowed.error in (STALLED, "call did not finish within 0.5 s")
    assert ok_values(after) == [2]


def test_max_timeouts_stops_a_job_after_that_many_timeouts(executor: SubprocessExecutor) -> None:
    """A non-terminating mutant must not spend the per-call limit on every input."""
    values = [1, -1, 2, -2, 3, -3, 4]
    capped, uncapped, other = executor.run(
        [
            ExecutionJob(
                module_source=LOOPS_SOURCE,
                function_name="loop_if_negative",
                inputs=[{"x": v} for v in values],
                max_timeouts=2,
            ),
            ExecutionJob(
                module_source=LOOPS_SOURCE,
                function_name="loop_if_negative",
                inputs=[{"x": v} for v in values[:3]],
            ),
            make_job("def g(x):\n    return x + 1", "g", [{"x": 1}]),
        ]
    )
    assert [o.status for o in capped[:4]] == ["ok", "timeout", "ok", "timeout"]
    assert [o.value for o in capped[:4]] == [1, None, 2, None]
    rest = capped[4:]
    assert len(rest) == 3
    assert all(is_not_run(o) for o in rest)
    assert {o.error for o in rest} == {
        f"{NOT_RUN_PREFIX}2 earlier calls of this job exceeded the per-call time limit "
        "(max_timeouts=2)"
    }
    assert [o.status for o in uncapped] == ["ok", "timeout", "ok"]
    assert ok_values(other) == [2]


def test_max_timeouts_counts_stalls_across_resumed_workers(tmp_path: Path) -> None:
    """A stall ends the worker; the resumed job still knows how many calls timed out."""
    stuck_in_c_source = """
    def f(x: int) -> int:
        if x < 0:
            sum(range(10 ** 13))  # C code: SIGALRM cannot interrupt it
        return x
    """
    [outcomes] = SubprocessExecutor(CONFIG).run(
        [
            ExecutionJob(
                module_source=textwrap.dedent(stuck_in_c_source),
                function_name="f",
                inputs=[{"x": v} for v in [1, -1, 2, -2, 3]],
                max_timeouts=1,
            )
        ]
    )
    assert [o.status for o in outcomes[:2]] == ["ok", "timeout"]
    assert outcomes[0].value == 1
    assert all(is_not_run(o) for o in outcomes[2:]), outcomes


def test_max_timeouts_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        ExecutionJob(module_source="", function_name="f", inputs=[], max_timeouts=0)
    assert make_job("def f(): return 1", "f", []).max_timeouts is None
    # The worker cannot import runtime.base (pydantic); it keeps its own copy of the prefix.
    assert WORKER_NOT_RUN_PREFIX == NOT_RUN_PREFIX


def test_worker_wall_clock_limit(tmp_path: Path) -> None:
    marker = tmp_path / "loads.txt"
    config = AuditConfig(exec_timeout_s=1.0, exec_total_timeout_s=5.0)
    slow_source = f"""
    import time
    with open({str(marker)!r}, "a") as handle:
        handle.write("load\\n")

    def slow(x: int) -> int:
        time.sleep(0.6)
        return x
    """
    slow, quick = SubprocessExecutor(config).run(
        [
            make_job(slow_source, "slow", [{"x": i} for i in range(16)]),
            make_job("def f(x): return -x", "f", [{"x": 4}]),
        ]
    )
    # F1 (adversarial review): the limit used to turn every input into an error,
    # including the calls that had already returned, so a correct but slow
    # function was reported as raising.  Calls that returned keep their results;
    # the calls the limit cut off are "not run" (neither a pass nor a failure).
    finished = [o for o in slow if o.status == "ok"]
    assert 1 <= len(finished) <= 8  # 0.6 s each within 5 s, after the worker's start-up
    assert ok_values(finished) == list(range(len(finished)))
    assert slow[: len(finished)] == finished
    assert all(is_not_run(o) for o in slow[len(finished) :])
    assert {o.error for o in slow[len(finished) :]} == {
        f"{NOT_RUN_PREFIX}the worker exceeded the wall-clock limit of 5 s "
        "(exec_total_timeout_s) before this call finished"
    }
    assert ok_values(quick) == [-4]
    # The slow job was the first job of its worker, so it is not run again.
    assert marker.read_text().count("load") == 1


# ---------------------------------------------------------------------------
# Crashes and resource exhaustion
# ---------------------------------------------------------------------------


def crash_source(marker: Path, body: str) -> str:
    return f"""
    import ctypes
    import os
    import signal

    with open({str(marker)!r}, "a") as handle:
        handle.write("load\\n")

    def f(x: int) -> int:
        if x == 2:
            {body}
        return x
    """


def test_crashing_jobs_are_isolated_and_other_jobs_keep_their_results(tmp_path: Path) -> None:
    exit_marker = tmp_path / "exit.txt"
    segv_marker = tmp_path / "segv.txt"
    kill_marker = tmp_path / "kill.txt"
    fine = "def ok(x: int) -> int:\n    return 10 * x"
    jobs = [
        make_job(fine, "ok", [{"x": 1}]),
        make_job(crash_source(exit_marker, "os._exit(3)"), "f", [{"x": 1}, {"x": 2}, {"x": 3}]),
        make_job(fine, "ok", [{"x": 2}, {"x": 3}]),
        make_job(crash_source(segv_marker, "ctypes.string_at(0)"), "f", [{"x": 2}]),
        make_job(fine, "ok", []),
        make_job(
            crash_source(kill_marker, "os.kill(os.getpid(), signal.SIGKILL)"), "f", [{"x": 2}]
        ),
        make_job(fine, "ok", [{"x": 4}]),
    ]
    results = SubprocessExecutor(CONFIG).run(jobs)
    assert ok_values(results[0]) == [10]
    # Only x == 2 crashes; the crash used to be reported for x == 1 and x == 3 too
    # (F2 of the adversarial review).
    assert [(o.status, o.value, o.error) for o in results[1]] == [
        ("ok", 1, None),
        ("error", None, "worker crashed: exit code 3"),
        ("ok", 3, None),
    ]
    assert ok_values(results[2]) == [20, 30]
    assert errors(results[3]) == ["worker crashed: signal 11 (SIGSEGV)"]
    assert results[4] == []
    assert errors(results[5]) == ["worker crashed: signal 9 (SIGKILL)"]
    assert ok_values(results[6]) == [40]
    # Each crashing job ran once in the shared worker or not at all, then once
    # alone; the exit job once more for the input after the crash.
    assert exit_marker.read_text().count("load") == 3
    assert segv_marker.read_text().count("load") == 1
    assert kill_marker.read_text().count("load") == 1


def test_crash_in_the_first_job_is_not_rerun(tmp_path: Path) -> None:
    marker = tmp_path / "first.txt"
    crashing, fine = SubprocessExecutor(CONFIG).run(
        [
            make_job(crash_source(marker, "os._exit(0)"), "f", [{"x": 2}]),
            make_job("def g(): return 'after'", "g", [{}]),
        ]
    )
    assert errors(crashing) == ["worker crashed: exit code 0"]
    assert ok_values(fine) == ["after"]
    assert marker.read_text().count("load") == 1


MEMORY_SOURCE = """
def instant(x: int) -> int:
    return len([0] * (10 ** 10))

def gradual(x: int) -> int:
    hog = []
    while True:
        hog.append(" " * (1 << 20))

def fine(x: int) -> int:
    return len([0] * 1000) + x
"""


def test_memory_exhaustion_is_an_error_not_a_crash_of_the_caller() -> None:
    config = AuditConfig(exec_timeout_s=10.0, exec_total_timeout_s=60.0, exec_memory_mb=512)
    instant, gradual, fine = SubprocessExecutor(config).run(
        [
            make_job(MEMORY_SOURCE, "instant", [{"x": 1}]),
            make_job(MEMORY_SOURCE, "gradual", [{"x": 1}, {"x": 2}]),
            make_job(MEMORY_SOURCE, "fine", [{"x": 1}]),
        ]
    )
    assert errors(instant) == ["MemoryError"]
    assert errors(gradual) == ["MemoryError", "MemoryError"]
    assert ok_values(fine) == [1001]


# ---------------------------------------------------------------------------
# module_path: sibling imports and working directory
# ---------------------------------------------------------------------------

SIBLING_MAIN = """
import os
import helper

def compute(x: int) -> list:
    with open("data.txt") as handle:
        data = handle.read().strip()
    return [helper.VALUE + x, os.path.basename(os.getcwd()), data]
"""


def test_module_path_makes_sibling_modules_and_files_available(tmp_path: Path) -> None:
    for name, value in [("alpha", 41), ("beta", 100)]:
        directory = tmp_path / name
        directory.mkdir()
        (directory / "helper.py").write_text(f"VALUE = {value}\n")
        (directory / "data.txt").write_text(f"data of {name}\n")
        (directory / "main.py").write_text(SIBLING_MAIN)
    alpha = str(tmp_path / "alpha" / "main.py")
    beta = str(tmp_path / "beta" / "main.py")
    jobs = [
        make_job(SIBLING_MAIN, "compute", [{"x": 1}], module_path=alpha),
        make_job(SIBLING_MAIN, "compute", [{"x": 1}], module_path=beta),
        make_job(SIBLING_MAIN, "compute", [{"x": 2}], module_path=alpha),
        make_job(SIBLING_MAIN, "compute", [{"x": 2}], module_path=None),
    ]
    alpha_1, beta_1, alpha_2, nowhere = SubprocessExecutor(CONFIG).run(jobs)
    assert ok_values(alpha_1) == [[42, "alpha", "data of alpha"]]
    assert ok_values(beta_1) == [[101, "beta", "data of beta"]]
    assert ok_values(alpha_2) == [[43, "alpha", "data of alpha"]]
    assert errors(nowhere) == ["import failed: ModuleNotFoundError: No module named 'helper'"]
    assert not list((tmp_path / "alpha").glob("__pycache__"))


MEMO_MAIN = """
import store

def count(n: int) -> int:
    store.SEEN[n] = store.SEEN.get(n, 0) + 1
    return store.SEEN[n]
"""


def test_sibling_modules_are_imported_afresh_for_every_job(tmp_path: Path) -> None:
    """State left in a sibling module by one job must not leak into the next (Engine 2 runs
    the original and every mutant as separate jobs of one worker)."""
    (tmp_path / "store.py").write_text("SEEN = {}\n")
    (tmp_path / "package").mkdir()
    (tmp_path / "package" / "__init__.py").write_text("CALLS = []\n")
    main = str(tmp_path / "main.py")
    with_package = MEMO_MAIN.replace("import store", "import store\nimport package") + (
        "\ndef record(n: int) -> int:\n    package.CALLS.append(n)\n    return len(package.CALLS)\n"
    )
    jobs = [
        make_job(with_package, "count", [{"n": 1}, {"n": 1}], module_path=main),
        make_job(with_package, "count", [{"n": 1}], module_path=main),
        make_job(with_package, "record", [{"n": 5}, {"n": 6}], module_path=main),
        make_job(with_package, "record", [{"n": 7}], module_path=main),
    ]
    first, second, third, fourth = SubprocessExecutor(CONFIG).run(jobs)
    assert ok_values(first) == [1, 2]  # state persists across the inputs of one job
    assert ok_values(second) == [1]
    assert ok_values(third) == [1, 2]
    assert ok_values(fourth) == [1]


def test_relative_module_path_is_resolved_against_the_callers_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "helper.py").write_text("VALUE = 7\n")
    (tmp_path / "data.txt").write_text("relative\n")
    monkeypatch.chdir(tmp_path)
    [outcomes] = SubprocessExecutor(CONFIG).run(
        [make_job(SIBLING_MAIN, "compute", [{"x": 0}], module_path="main.py")]
    )
    assert ok_values(outcomes) == [[7, tmp_path.name, "relative"]]


def test_module_path_in_a_missing_directory_still_runs(tmp_path: Path) -> None:
    missing = str(tmp_path / "does" / "not" / "exist.py")
    [outcomes] = SubprocessExecutor(CONFIG).run(
        [make_job("def f(x): return x * 3", "f", [{"x": 3}], module_path=missing)]
    )
    assert ok_values(outcomes) == [9]


# ---------------------------------------------------------------------------
# Environment, determinism, throughput, start-up failures
# ---------------------------------------------------------------------------

DETERMINISM_SOURCE = """
import os
import random

def fingerprint(text: str) -> list:
    return [
        hash(text),
        sorted({text, text + "x", text + "y"}, key=hash),
        list({text: 1, text + "z": 2, text * 2: 3}),
        list({text, "apple", "banana", "cherry"}),
        random.random(),
        os.environ.get("CUSTODES_RUNTIME_CHECK"),
        os.environ.get("PYTHONHASHSEED"),
        os.environ.get("PYTHONDONTWRITEBYTECODE"),
    ]
"""


def test_results_are_deterministic_across_worker_processes() -> None:
    jobs = [
        make_job(DETERMINISM_SOURCE, "fingerprint", [{"text": t} for t in ["a", "spec", "audit"]])
    ] * 3
    first = SubprocessExecutor(CONFIG).run(jobs)
    second = SubprocessExecutor(CONFIG).run(jobs)
    assert first == second
    assert first[0] == first[1] == first[2]
    value = first[0][0].value
    assert isinstance(value, list)
    assert value[4] == FIRST_RANDOM_AFTER_SEED_0
    assert value[5:] == ["0", "0", "1"]
    expected_hash = subprocess.run(
        [sys.executable, "-c", "print(hash('a'))"],
        env={**os.environ, "PYTHONHASHSEED": "0"},
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout.strip()
    assert value[0] == int(expected_hash)


def test_contract_decorators_are_inert_in_the_worker() -> None:
    source = """
    from custodes import ensures, requires

    @requires("x > 0")
    @ensures("result > 100")
    def f(x: int) -> int:
        return x
    """
    [outcomes] = SubprocessExecutor(CONFIG).run([make_job(source, "f", [{"x": -1}])])
    assert ok_values(outcomes) == [-1]


def test_large_batch_completes_quickly() -> None:
    source = """
    def f(x: int, xs: list[int]) -> list[int]:
        return [x + len(xs), sum(xs)]
    """
    jobs = [
        make_job(source, "f", [{"x": j * i, "xs": [i, j, 1]} for i in range(200)])
        for j in range(50)
    ]
    start = time.monotonic()
    results = SubprocessExecutor(AuditConfig()).run(jobs)
    elapsed = time.monotonic() - start
    assert elapsed < 30
    for j, outcomes in enumerate(results):
        assert ok_values(outcomes) == [[j * i + 3, i + j + 1] for i in range(200)]


def test_missing_interpreter_raises_execution_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "executable", "/nonexistent/custodes-python")
    with pytest.raises(ExecutionError, match="cannot start the sandbox worker"):
        SubprocessExecutor(CONFIG).run([make_job("def f(): return 1", "f", [{}])])


def test_worker_that_fails_before_user_code_raises_execution_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    false = shutil.which("false")
    if false is None:
        pytest.skip("no `false` executable on this system")
    monkeypatch.setattr(sys, "executable", false)
    with pytest.raises(ExecutionError, match="failed before running any user code"):
        SubprocessExecutor(CONFIG).run([make_job("def f(): return 1", "f", [{}])])


def test_inputs_beyond_the_nesting_limit_raise_execution_error() -> None:
    nested: list[JsonValue] = []
    for _ in range(MAX_RESULT_DEPTH + 1):
        nested = [nested]
    with pytest.raises(ExecutionError, match="inputs of job 0 cannot be sent"):
        SubprocessExecutor(CONFIG).run([make_job("def f(xs): return 1", "f", [{"xs": nested}])])


def _fresh_interpreter_address_space_mb() -> float | None:
    script = (
        "import os\n"
        "try:\n"
        "    pages = int(open('/proc/self/statm').read().split()[0])\n"
        "except OSError:\n"
        "    print('none')\n"
        "else:\n"
        "    print(pages * os.sysconf('SC_PAGE_SIZE') / 2**20)\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True, timeout=60
    ).stdout.strip()
    return None if out == "none" else float(out)


def test_memory_limit_below_the_workers_own_use_raises_execution_error() -> None:
    in_use = _fresh_interpreter_address_space_mb()
    if in_use is None or in_use <= 64:
        pytest.skip("this platform's interpreter fits in 64 MB of address space")
    config = AuditConfig(exec_memory_mb=64, exec_timeout_s=1.0)
    with pytest.raises(ExecutionError, match="exec_memory_mb=64 is below the address space"):
        SubprocessExecutor(config).run([make_job("def f(): return 1", "f", [{}])])


def test_worker_output_parsing_ignores_damaged_and_unexpected_lines(tmp_path: Path) -> None:
    jobs = [
        make_job("def f(x): return x", "f", [{"x": 1}]),
        make_job("def f(x): return x", "f", [{"x": 1}, {"x": 2}]),
        make_job("def f(x): return x", "f", [{"x": 1}]),
    ]
    lines = [
        '{"t":"ready"}',
        "[1, 2, 3]",
        '{"t":"job","job":0,"outcomes":[["ok",{"$int":"0x10"},null]]}',
        '{"t":"job","job":0,"outcomes":[["ok",99,null]]}',  # duplicate: first one wins
        '{"t":"job","job":1,"outcomes":[["ok",1,null]]}',  # wrong count
        '{"t":"job","job":2,"outcomes":[["crashed",null,null]]}',  # invalid status
        '{"t":"job","job":7,"outcomes":[]}',  # not a requested job
        '{"t":"job","job":2,"outcomes":[["ok",1]]}',  # malformed triple
        '{"t":"job","job":1,"outcomes":[["ok",1,null],["timeout",null,"slow"]',  # cut short
    ]
    path = tmp_path / "stdout.jsonl"
    path.write_text("\n".join(lines))
    counts = {index: len(job.inputs) for index, job in enumerate(jobs)}
    ready, outcomes = _read_output(str(path), counts)
    assert ready
    assert outcomes == {0: [ExecOutcome(status="ok", value=16)]}
    path.write_text('{"t":"job","job":0,"outcomes":[["ok",1,null]]}\n')
    assert _read_output(str(path), {0: 1}) == (False, {0: [ExecOutcome(status="ok", value=1)]})


def test_worker_progress_parsing_keeps_only_consecutive_calls(tmp_path: Path) -> None:
    lines = [
        '{"t":"ready"}',
        '{"t":"loaded","job":0}',
        '{"t":"call","job":0,"k":0,"o":["ok",1,null]}',
        '{"t":"call","job":0,"k":2,"o":["ok",3,null]}',  # a gap: ignored
        '{"t":"call","job":0,"k":1,"o":["timeout",null,"slow"]}',
        '{"t":"call","job":0,"k":2,"o":["bogus",null,null]}',  # invalid status
        '{"t":"call","job":5,"k":0,"o":["ok",1,null]}',  # not a requested job
        '{"t":"loaded","job":1}',
        '{"t":"call","job":1,"k":0,"o":["ok",1,null]',  # cut short
    ]
    path = tmp_path / "stdout.jsonl"
    path.write_text("\n".join(lines))
    progress = _read_progress(str(path), {0: 3, 1: 2, 2: 1})
    assert progress[0].loaded
    assert progress[0].outcomes == [
        ExecOutcome(status="ok", value=1),
        ExecOutcome(status="timeout", error="slow"),
    ]
    assert progress[1].loaded
    assert progress[1].outcomes == []
    assert 2 not in progress
    assert 5 not in progress


# ---------------------------------------------------------------------------
# Cancellation (MCP-2)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not Path("/proc/self/status").exists(), reason="needs Linux /proc")
def test_cancelling_the_scope_kills_the_worker_and_raises(tmp_path: Path) -> None:
    """A cancelled :class:`CancellationToken` kills the running worker; ``run`` raises.

    The call would otherwise run for an hour (the limits below); the token is
    cancelled from another thread once the worker has recorded its pid.
    """
    import threading

    from custodes.cancellation import CancellationToken, cancellation_scope
    from custodes.errors import OperationCancelled

    marker = tmp_path / "pid"
    source = f"""
    import os

    def spin(x: int) -> int:
        with open({str(marker)!r}, "w") as handle:
            handle.write(str(os.getpid()))
        while True:
            pass
    """
    hour = AuditConfig(exec_timeout_s=3600.0, exec_total_timeout_s=3600.0)
    token = CancellationToken()
    stop_waiting = threading.Event()

    def cancel_once_started() -> None:
        while not marker.exists() or not marker.read_text():
            if stop_waiting.wait(0.05):
                return
        token.cancel()

    canceller = threading.Thread(target=cancel_once_started)
    canceller.start()
    try:
        with cancellation_scope(token), pytest.raises(OperationCancelled):
            SubprocessExecutor(hour).run([make_job(source, "spin", [{"x": 1}, {"x": 2}])])
    finally:
        stop_waiting.set()
        canceller.join()
    pid = int(marker.read_text())
    status = Path(f"/proc/{pid}/status")
    assert not status.exists() or "State:\tZ" in status.read_text()  # killed and reaped


def test_a_token_cancelled_before_the_run_starts_no_worker(tmp_path: Path) -> None:
    from custodes.cancellation import CancellationToken, cancellation_scope
    from custodes.errors import OperationCancelled

    marker = tmp_path / "ran"
    source = f"""
    def touch(x: int) -> int:
        open({str(marker)!r}, "w").close()
        return x
    """
    token = CancellationToken()
    token.cancel()
    with cancellation_scope(token), pytest.raises(OperationCancelled):
        SubprocessExecutor(CONFIG).run([make_job(source, "touch", [{"x": 1}])])
    assert not marker.exists()


def test_waiting_for_a_worker_ends_when_it_exits_or_at_the_time_limit() -> None:
    """The sandbox waits for the worker on its exit (a pidfd on Linux), not by polling."""
    quick = subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"])
    assert _wait_for_exit(quick, 60.0) is True
    assert quick.returncode == 3
    slow = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert _wait_for_exit(slow, 0.2) is False
        assert slow.poll() is None
    finally:
        slow.kill()
        slow.wait()
