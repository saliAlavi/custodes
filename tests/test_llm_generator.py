"""Tests for the optional LLM spec generator (:mod:`custodes.llm.generator`, ARCHITECTURE §4.8).

No test touches the network.  LLM calls are the one thing tests may fake (CLAUDE.md), and
they are faked at two levels:

* a minimal fake client injected with ``client=...`` (records the request keyword
  arguments, returns real SDK response objects built with ``model_validate``), used for
  request construction, ordering, concurrency and response handling;
* the real ``anthropic`` / ``openai`` client with an ``httpx2.MockTransport``, used to check
  that the real SDK accepts and serialises the request and that its typed errors are
  mapped to :class:`~custodes.errors.LLMUnavailableError`.

The grammar the system prompt teaches is checked against the real clause parser, and the
"no SDK import" rule is checked in fresh interpreters.
"""

from __future__ import annotations

import doctest
import json
import re
import subprocess
import sys
import threading
from collections.abc import Callable, Sequence
from importlib.abc import MetaPathFinder
from importlib.machinery import ModuleSpec
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from custodes.errors import LLMUnavailableError, UnsupportedExpressionError
from custodes.ir.parser import build_spec, parse_clause, parse_signature
from custodes.ir.schema import ClauseKind
from custodes.llm import generator as gen_module
from custodes.llm.generator import (
    ANTHROPIC_FALLBACK_BETA,
    DEFAULT_MAX_TOKENS,
    DEFAULT_MODEL,
    INSTALL_HINT,
    PROMPT_EXAMPLES,
    PROVIDERS,
    SPEC_SCHEMA_NAME,
    SYSTEM_PROMPT,
    AnthropicGenerator,
    GeneratedSpec,
    OpenAIGenerator,
    SpecGenerator,
    build_user_prompt,
    generator_for,
    parse_generated_spec,
    provider_for,
    spec_json_schema,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
REQUIREMENT = "Withdraw amount from balance; the balance may not go negative."
SIGNATURE = "def withdraw(balance: int, amount: int) -> int"
VALID_JSON = '{"requires": ["0 <= amount <= balance"], "ensures": ["result == balance - amount"]}'
VALID_SPEC = (["0 <= amount <= balance"], ["result == balance - amount"])

_CREDENTIAL_ENV = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_PROFILE",
    "ANTHROPIC_CONFIG_DIR",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_IDENTITY_TOKEN",
    "ANTHROPIC_IDENTITY_TOKEN_FILE",
    "ANTHROPIC_FEDERATION_RULE_ID",
    "ANTHROPIC_ORGANIZATION_ID",
    "ANTHROPIC_SERVICE_ACCOUNT_ID",
    "ANTHROPIC_WORKSPACE_ID",
    "OPENAI_API_KEY",
    "OPENAI_ADMIN_KEY",
    "OPENAI_BASE_URL",
)


# ---------------------------------------------------------------------------
# Fixtures and fakes
# ---------------------------------------------------------------------------


@pytest.fixture
def no_credentials(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No provider credentials in the environment and no ``ant auth login`` profile on disk."""
    for name in _CREDENTIAL_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))


@pytest.fixture
def anthropic_sdk() -> ModuleType:
    """The installed ``anthropic`` package (the tests need it for response types)."""
    module: ModuleType = pytest.importorskip("anthropic")
    return module


@pytest.fixture
def openai_sdk() -> ModuleType:
    """The installed ``openai`` package (the tests need it for response types)."""
    module: ModuleType = pytest.importorskip("openai")
    return module


Reply = Any  # an SDK response object, or an exception to raise


class FakeEndpoint:
    """A ``create(**kwargs)`` endpoint that records requests and plays back replies.

    Reply ``i`` answers the ``i``-th call; the last reply repeats.  Thread-safe, because
    the generators send samples concurrently.
    """

    def __init__(self, replies: Sequence[Reply], on_call: Callable[[], None] | None = None):
        self._replies = list(replies)
        self._lock = threading.Lock()
        self._on_call = on_call
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        """Record the request and return (or raise) the next reply."""
        with self._lock:
            self.calls.append(kwargs)
            reply = self._replies[min(len(self.calls), len(self._replies)) - 1]
        if self._on_call is not None:
            self._on_call()
        if isinstance(reply, BaseException):
            raise reply
        return reply


def fake_anthropic_client(
    replies: Sequence[Reply], on_call: Callable[[], None] | None = None
) -> tuple[Any, FakeEndpoint]:
    """A fake with the ``client.beta.messages.create`` surface."""
    endpoint = FakeEndpoint(replies, on_call)
    return SimpleNamespace(beta=SimpleNamespace(messages=endpoint)), endpoint


def fake_openai_client(replies: Sequence[Reply]) -> tuple[Any, FakeEndpoint]:
    """A fake with the ``client.responses.create`` surface."""
    endpoint = FakeEndpoint(replies)
    return SimpleNamespace(responses=endpoint), endpoint


def claude_message_json(
    *texts: str,
    stop_reason: str = "end_turn",
    category: str | None = None,
    thinking: bool = False,
) -> dict[str, Any]:
    """A Messages API response body."""
    content: list[dict[str, Any]] = []
    if thinking:
        content.append({"type": "thinking", "thinking": "", "signature": "sig"})
    content.extend({"type": "text", "text": text} for text in texts)
    body: dict[str, Any] = {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": DEFAULT_MODEL,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 10},
    }
    if category is not None:
        body["stop_details"] = {"type": "refusal", "category": category, "explanation": "no"}
    return body


def claude_message(*texts: str, **kwargs: Any) -> Any:
    """A real ``BetaMessage`` (validated by the SDK's own model)."""
    from anthropic.types.beta import BetaMessage

    return BetaMessage.model_validate(claude_message_json(*texts, **kwargs))


def openai_response_json(
    text: str | None = None,
    *,
    refusal: str | None = None,
    status: str = "completed",
    incomplete_reason: str | None = None,
) -> dict[str, Any]:
    """A Responses API response body."""
    content: list[dict[str, Any]] = []
    if text is not None:
        content.append({"type": "output_text", "text": text, "annotations": []})
    if refusal is not None:
        content.append({"type": "refusal", "refusal": refusal})
    body: dict[str, Any] = {
        "id": "resp_test",
        "object": "response",
        "created_at": 0,
        "model": "gpt-5",
        "output": [
            {
                "type": "message",
                "id": "msg_test",
                "role": "assistant",
                "status": "completed" if status == "completed" else "incomplete",
                "content": content,
            }
        ],
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "status": status,
    }
    if incomplete_reason is not None:
        body["incomplete_details"] = {"reason": incomplete_reason}
    return body


def openai_response(text: str | None = None, **kwargs: Any) -> Any:
    """A real ``openai.types.responses.Response``."""
    from openai.types.responses import Response

    return Response.model_validate(openai_response_json(text, **kwargs))


class Wire:
    """Captures the HTTP requests a real SDK client sends to an ``httpx2.MockTransport``."""

    def __init__(self, status: int, body: dict[str, Any] | None, *, fail: bool = False):
        self.status = status
        self.body = body
        self.fail = fail
        self.requests: list[Any] = []

    def handler(self, request: Any) -> Any:
        """Record ``request`` and answer it (or fail the connection)."""
        import httpx2

        self.requests.append(request)
        if self.fail:
            raise httpx2.ConnectError("connection refused", request=request)
        return httpx2.Response(self.status, json=self.body)

    def http_client(self) -> Any:
        """An ``httpx2.Client`` that never leaves the process."""
        import httpx2

        return httpx2.Client(transport=httpx2.MockTransport(self.handler))

    def json_body(self, index: int = 0) -> Any:
        """The JSON body of the ``index``-th request."""
        return json.loads(self.requests[index].content)


def real_anthropic(wire: Wire) -> Any:
    """The real Anthropic client, wired to ``wire`` (no retries, no network)."""
    import anthropic

    return anthropic.Anthropic(api_key="sk-test", http_client=wire.http_client(), max_retries=0)


def real_openai(wire: Wire) -> Any:
    """The real OpenAI client, wired to ``wire`` (no retries, no network)."""
    import openai

    return openai.OpenAI(api_key="sk-test", http_client=wire.http_client(), max_retries=0)


def anthropic_error_body(kind: str, message: str) -> dict[str, Any]:
    """An Anthropic API error body."""
    return {"type": "error", "error": {"type": kind, "message": message}}


def openai_error_body(kind: str, message: str) -> dict[str, Any]:
    """An OpenAI API error body."""
    return {"error": {"type": kind, "message": message, "code": kind, "param": None}}


# ---------------------------------------------------------------------------
# Parsing model output
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "requires", "ensures"),
    [
        pytest.param(VALID_JSON, *VALID_SPEC, id="plain-json"),
        pytest.param(f"```json\n{VALID_JSON}\n```", *VALID_SPEC, id="json-fence"),
        pytest.param(f"```\n{VALID_JSON}\n```\n", *VALID_SPEC, id="bare-fence"),
        pytest.param(
            f"Here is my specification:\n\n{VALID_JSON}\n\nIt rejects overdrafts.",
            *VALID_SPEC,
            id="prose-around",
        ),
        pytest.param(
            f"Using a set {{like this}} first.\n{VALID_JSON}", *VALID_SPEC, id="braces-in-prose"
        ),
        pytest.param('{"note": "draft"}\n' + VALID_JSON, *VALID_SPEC, id="unrelated-object-first"),
        pytest.param('{"spec": ' + VALID_JSON + "}", *VALID_SPEC, id="wrapped-object"),
        pytest.param("[" + VALID_JSON + "]", *VALID_SPEC, id="inside-array"),
        pytest.param(
            '{\n  "requires": [\n    "0 <= amount <= balance"\n  ],\n'
            '  "ensures": [\n    "result == balance - amount"\n  ]\n}',
            *VALID_SPEC,
            id="pretty-printed",
        ),
        pytest.param(
            '{"requires": ["0 <= amount <= balance",], "ensures": ["result == balance - amount",],}',
            *VALID_SPEC,
            id="trailing-commas-tolerated",
        ),
        pytest.param(
            '{"requires": [], "ensures": ["s == \\"a, ]\\"", "t == \\"{,}\\""],}',
            [],
            ['s == "a, ]"', 't == "{,}"'],
            id="trailing-comma-repair-keeps-strings",
        ),
        pytest.param('{"ensures": ["result >= 0"]}', [], ["result >= 0"], id="missing-requires"),
        pytest.param('{"requires": ["x > 0"]}', ["x > 0"], [], id="missing-ensures"),
        pytest.param('{"requires": null, "ensures": null}', [], [], id="null-fields"),
        pytest.param('{"requires": [], "ensures": []}', [], [], id="empty-spec"),
        pytest.param(
            '{"requires": "x > 0", "ensures": "result == x"}',
            ["x > 0"],
            ["result == x"],
            id="single-string-fields",
        ),
        pytest.param(
            '{"requires": ["  x > 0  ", "", "   "], "ensures": ["\\tresult == x\\n"]}',
            ["x > 0"],
            ["result == x"],
            id="clauses-stripped-empty-dropped",
        ),
        pytest.param(
            '{"requires": [], "ensures": ["result == x"], "explanation": "identity"}',
            [],
            ["result == x"],
            id="extra-keys-ignored",
        ),
        pytest.param(
            '{"requires": [], "ensures": ["s == \\"ünïcødé ∀\\""]}',
            [],
            ['s == "ünïcødé ∀"'],
            id="unicode",
        ),
    ],
)
def test_parse_accepts_many_output_shapes(
    text: str, requires: list[str], ensures: list[str]
) -> None:
    spec = parse_generated_spec(text)
    assert spec == GeneratedSpec(requires=requires, ensures=ensures, raw=text, error=None)


@pytest.mark.parametrize(
    ("text", "error_fragment"),
    [
        pytest.param("", "no JSON object", id="empty"),
        pytest.param("I cannot write a spec for that.", "no JSON object", id="prose-only"),
        pytest.param('{"pre": ["x > 0"], "post": []}', "no JSON object", id="wrong-keys"),
        pytest.param("{}", "no JSON object", id="empty-object"),
        pytest.param(
            "{'requires': ['x > 0'], 'ensures': []}", "no JSON object", id="single-quotes"
        ),
        pytest.param('{"requires": ["x > 0"], "ensures": [', "no JSON object", id="truncated"),
        pytest.param('["x > 0", "result == x"]', "no JSON object", id="bare-array"),
        pytest.param('{"requires": 3, "ensures": []}', "got a number", id="number-field"),
        pytest.param(
            '{"requires": [], "ensures": {"a": "result > 0"}}', "got an object", id="object-field"
        ),
        pytest.param('{"requires": true, "ensures": []}', "got a boolean", id="bool-field"),
        pytest.param(
            '{"requires": ["x > 0", 1], "ensures": []}',
            "only strings, got a number",
            id="number-item",
        ),
        pytest.param(
            '{"requires": [], "ensures": [["result > 0"]]}',
            "only strings, got an array",
            id="nested",
        ),
        pytest.param(
            '{"requires": [null], "ensures": []}', "only strings, got null", id="null-item"
        ),
    ],
)
def test_parse_reports_unusable_output_as_an_invalid_sample(text: str, error_fragment: str) -> None:
    spec = parse_generated_spec(text)
    assert spec.requires == []
    assert spec.ensures == []
    assert spec.raw == text
    assert spec.error is not None
    assert error_fragment in spec.error


def test_parse_survives_pathologically_nested_json() -> None:
    depth = 200_000
    text = '{"requires": ' + "[" * depth + "]" * depth + ', "ensures": []}'
    spec = parse_generated_spec(text)
    assert spec.error is not None
    assert spec.raw == text


def test_parse_takes_the_first_spec_object() -> None:
    first = '{"requires": [], "ensures": ["result == 1"]}'
    second = '{"requires": [], "ensures": ["result == 2"]}'
    assert parse_generated_spec(f"{first}\nor\n{second}").ensures == ["result == 1"]


_JSONISH = st.lists(
    st.sampled_from(
        [
            *("{", "}", "[", "]", ":", ",", " ", "\n", '"', "\\", "```", "json", "null", "1"),
            *('"requires"', '"ensures"', '"x > 0"', '"result == x"', "[]", "true"),
        ]
    ),
    max_size=40,
).map("".join)


@settings(max_examples=400, derandomize=True, database=None, deadline=None)
@given(st.one_of(st.text(max_size=200), _JSONISH))
def test_parse_never_raises_and_keeps_the_raw_text(text: str) -> None:
    spec = parse_generated_spec(text)
    assert spec.raw == text
    if spec.error is not None:
        assert spec.requires == []
        assert spec.ensures == []
    assert all(clause and clause == clause.strip() for clause in spec.requires + spec.ensures)


_CLAUSE = st.text(min_size=1, max_size=30).filter(lambda s: s.strip() == s and s != "")
_PROSE = st.text(alphabet=st.characters(exclude_characters="{}"), max_size=40)


@settings(max_examples=300, derandomize=True, database=None, deadline=None)
@given(st.lists(_CLAUSE, max_size=4), st.lists(_CLAUSE, max_size=4), _PROSE, _PROSE)
def test_parse_round_trips_any_spec_wrapped_in_prose(
    requires: list[str], ensures: list[str], before: str, after: str
) -> None:
    text = before + json.dumps({"requires": requires, "ensures": ensures}) + after
    spec = parse_generated_spec(text)
    assert spec.error is None
    assert (spec.requires, spec.ensures) == (requires, ensures)


def test_generated_spec_is_frozen_and_strict() -> None:
    spec = parse_generated_spec(VALID_JSON)
    with pytest.raises(ValidationError):
        spec.raw = "changed"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        GeneratedSpec(requires=[], ensures=[], raw="", unexpected=1)  # type: ignore[call-arg]
    assert GeneratedSpec(requires=["x > 0"], ensures=[], raw="r").error is None


def test_module_doctests_pass() -> None:
    result = doctest.testmod(gen_module)
    assert result.failed == 0
    assert result.attempted >= 4


# ---------------------------------------------------------------------------
# Prompt contents
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fragment",
    [
        "`result`",
        "requires",
        "ensures",
        "implies(a, b)",
        "iff(a, b)",
        "xor(a, b)",
        'forall("i", lo, hi, body)',
        'exists("i", lo, hi, body)',
        "hi is exclusive",
        "abs(x)",
        "min(a, b, ...)",
        "max(a, b, ...)",
        "len(s)",
        "int(x)",
        "float(x)",
        "including chains",
        "a if cond else b",
        "Indexing",
        "No slices",
        "comprehensions",
        "method calls",
        "any other function call",
        "int, float, bool, str, or list[T]",
        '{"requires": ["<clause>", ...], "ensures": ["<clause>", ...]}',
        "exactly one JSON object",
    ],
)
def test_system_prompt_explains_the_clause_grammar(fragment: str) -> None:
    assert fragment in SYSTEM_PROMPT


def test_user_prompt_contains_requirement_and_signature() -> None:
    prompt = build_user_prompt(f"  {REQUIREMENT}\n", f"{SIGNATURE}\n")
    assert f"<requirement>\n{REQUIREMENT}\n</requirement>" in prompt
    assert f"<signature>\n{SIGNATURE}\n</signature>" in prompt
    assert "one specification" in prompt
    assert '{"requires": [...], "ensures": [...]}' in prompt
    assert REQUIREMENT not in SYSTEM_PROMPT  # the system prompt is request-independent


@pytest.mark.parametrize(("requirement", "signature", "answer"), PROMPT_EXAMPLES)
def test_prompt_examples_are_valid_specs(requirement: str, signature: str, answer: str) -> None:
    assert f"Requirement: {requirement}\nSignature: {signature}\nAnswer: {answer}" in SYSTEM_PROMPT
    spec = parse_generated_spec(answer)
    assert spec.error is None
    assert spec.ensures
    name, params, return_type = parse_signature(signature)
    built = build_spec(name, params, return_type, requires=spec.requires, ensures=spec.ensures)
    assert len(built.postconditions) == len(spec.ensures)


_GRAMMAR_SIGNATURE = "def f(x: int, y: float, b: bool, s: str, xs: list[int]) -> int"

_ALLOWED_BY_PROMPT = [
    "x + 1 == result",
    "x - 1 < x * 2",
    "y / 2 >= 0.5",
    "x // 2 >= x % 3",
    "x ** 2 >= 0 and x ** 0 == 1 and y ** 16 >= 0",
    "-x <= +x",
    "0 <= result < len(xs)",
    "x in xs and x not in xs",
    '"a" in s and "b" not in s',
    's + "b" != s and xs + xs != xs',
    "x > 0 and not b or y < 1.0",
    "b == True or b == False",
    "implies(x > 0, result > 0)",
    "iff(b, x > 0)",
    "xor(b, x > 0)",
    "result == (x if b else -x)",
    "xs[0] >= 0 and xs[-1] >= 0",
    's[0] == "a" and s[-1] == "z"',
    'forall("i", 0, len(xs), xs[i] >= 0)',
    'exists("j", 0, len(xs), xs[j] == result)',
    'forall("i", 0, len(xs), forall("k", i, len(xs), xs[i] <= xs[k]))',
    "abs(x) >= 0",
    "min(x, 0) <= max(x, 0, result)",
    "len(s) >= 0",
    "int(y) <= y + 1",
    "float(x) == x",
    "bool(x) or x == 0",
]


@pytest.mark.parametrize("clause", _ALLOWED_BY_PROMPT)
def test_constructs_the_prompt_allows_are_accepted_by_the_parser(clause: str) -> None:
    # custodes: ignore[NO_ASSERTIONS] -- the check is that parsing does not raise
    _name, params, return_type = parse_signature(_GRAMMAR_SIGNATURE)
    parse_clause(clause, ClauseKind.ENSURES, params, return_type)


_REJECTED_BY_PROMPT = [
    ("sum(xs) > 0", ClauseKind.ENSURES),
    ("all(v > 0 for v in xs)", ClauseKind.ENSURES),
    ("any([v > 0 for v in xs])", ClauseKind.ENSURES),
    ("sorted(xs) == xs", ClauseKind.ENSURES),
    ("x in range(3)", ClauseKind.ENSURES),
    ("isinstance(x, int)", ClauseKind.ENSURES),
    ("xs.count(0) == 0", ClauseKind.ENSURES),
    ("len(s.upper()) > 0", ClauseKind.ENSURES),
    ("[v for v in xs] == xs", ClauseKind.ENSURES),
    ("(lambda: 1)() == 1", ClauseKind.ENSURES),
    ("xs[1:] == xs", ClauseKind.ENSURES),
    ("x in [1, 2]", ClauseKind.ENSURES),
    ("x in (1, 2)", ClauseKind.ENSURES),
    ("x in {1, 2}", ClauseKind.ENSURES),
    ("max(x, y=1) > 0", ClauseKind.ENSURES),
    ("b is True", ClauseKind.ENSURES),
    ("(z := x) > 0", ClauseKind.ENSURES),
    ("x ** x > 0", ClauseKind.ENSURES),
    ("x ** 17 > 0", ClauseKind.ENSURES),
    ("forall(i, 0, 1, True)", ClauseKind.ENSURES),
    ('forall("x", 0, 1, True)', ClauseKind.ENSURES),
    ('forall("result", 0, 1, True)', ClauseKind.ENSURES),
    ("min(x) > 0", ClauseKind.ENSURES),
    ('f"{x}" == s', ClauseKind.ENSURES),
    ("result > 0", ClauseKind.REQUIRES),
]


@pytest.mark.parametrize(("clause", "kind"), _REJECTED_BY_PROMPT)
def test_constructs_the_prompt_forbids_are_rejected_by_the_parser(
    clause: str, kind: ClauseKind
) -> None:
    _name, params, return_type = parse_signature(_GRAMMAR_SIGNATURE)
    with pytest.raises(UnsupportedExpressionError):
        parse_clause(clause, kind, params, return_type)


def test_json_schema_requires_both_lists_of_strings() -> None:
    schema = spec_json_schema()
    assert schema == {
        "type": "object",
        "properties": {
            "requires": {"type": "array", "items": {"type": "string"}},
            "ensures": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["requires", "ensures"],
        "additionalProperties": False,
    }
    schema["required"] = []
    assert spec_json_schema()["required"] == ["requires", "ensures"]  # a fresh copy each time


# ---------------------------------------------------------------------------
# Provider table and generator_for
# ---------------------------------------------------------------------------


def test_provider_table() -> None:
    expected: dict[str, object] = {
        "claude": AnthropicGenerator,
        "gpt": OpenAIGenerator,
        "o1": OpenAIGenerator,
        "o3": OpenAIGenerator,
        "o4": OpenAIGenerator,
    }
    assert dict[str, object](PROVIDERS) == expected
    with pytest.raises(TypeError):
        PROVIDERS["llama"] = OpenAIGenerator  # type: ignore[index]
    assert DEFAULT_MODEL == "claude-opus-5-5"
    assert provider_for(DEFAULT_MODEL) is AnthropicGenerator


@pytest.mark.parametrize(
    ("model", "provider"),
    [
        ("claude-opus-5-5", AnthropicGenerator),
        ("claude-haiku-4-5", AnthropicGenerator),
        ("  claude-sonnet-5-5 \n", AnthropicGenerator),
        ("gpt-5", OpenAIGenerator),
        ("gpt-4.1-mini", OpenAIGenerator),
        ("o1", OpenAIGenerator),
        ("o3-mini", OpenAIGenerator),
        ("o4-mini", OpenAIGenerator),
    ],
)
def test_provider_for_matches_model_name_prefixes(model: str, provider: object) -> None:
    assert provider_for(model) is provider


@pytest.mark.parametrize(
    "model",
    [
        "",
        "   ",
        "llama-3-70b",
        "claudette",
        "o2-mini",
        "gemini-2.5-pro",
        "anthropic/claude-opus-5-5",
    ],
)
def test_unknown_model_prefix_is_llm_unavailable_listing_the_prefixes(model: str) -> None:
    with pytest.raises(LLMUnavailableError) as info:
        generator_for(model)
    assert not isinstance(info.value, ValueError)
    message = str(info.value)
    for prefix in ("'claude'", "'gpt'", "'o1'", "'o3'", "'o4'"):
        assert prefix in message
    assert repr(model) in message


def test_unknown_prefix_is_rejected_before_any_sdk_import(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "anthropic", None)
    monkeypatch.setitem(sys.modules, "openai", None)
    with pytest.raises(LLMUnavailableError, match="supported model-name prefixes"):
        generator_for("mistral-large")


def test_missing_anthropic_package_gives_the_install_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setitem(sys.modules, "anthropic", None)  # `import anthropic` now fails
    with pytest.raises(LLMUnavailableError, match=re.escape(INSTALL_HINT)) as info:
        generator_for("claude-opus-5-5")
    assert "`anthropic`" in str(info.value)
    with pytest.raises(LLMUnavailableError, match=re.escape(INSTALL_HINT)):
        AnthropicGenerator(client=SimpleNamespace())  # type: ignore[arg-type]  # needs the SDK too


def test_the_install_hint_names_the_extra_for_every_way_of_installing() -> None:
    """G09, revised by ADR 0018: Custodes is on PyPI now, so the hint leads with the extra there.

    Until ADR 0018 the hint had to avoid PyPI, where the name belonged to no release.
    """
    assert INSTALL_HINT.startswith("pip install 'custodes[llm]'")
    assert "uv tool install 'custodes[llm]'" in INSTALL_HINT
    assert "uv sync --extra llm" in INSTALL_HINT
    assert "checkout" in INSTALL_HINT


class _BlockImports(MetaPathFinder):
    """Import hook that makes the named top-level packages unimportable."""

    def __init__(self, *blocked: str) -> None:
        self.blocked = blocked
        self.attempts: list[str] = []

    def find_spec(
        self, fullname: str, path: Sequence[str] | None, target: ModuleType | None = None
    ) -> ModuleSpec | None:
        if fullname.partition(".")[0] in self.blocked:
            self.attempts.append(fullname)
            raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)
        return None


@pytest.fixture
def block_openai(monkeypatch: pytest.MonkeyPatch) -> _BlockImports:
    """Make ``openai`` unimportable through the import machinery (``monkeypatch`` restores it)."""
    blocker = _BlockImports("openai")
    for name in [m for m in sys.modules if m == "openai" or m.startswith("openai.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(sys, "meta_path", [blocker, *sys.meta_path])
    return blocker


def test_missing_openai_package_gives_the_install_hint(
    monkeypatch: pytest.MonkeyPatch, block_openai: _BlockImports
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    with pytest.raises(LLMUnavailableError, match=re.escape(INSTALL_HINT)) as info:
        generator_for("gpt-5")
    assert "`openai`" in str(info.value)
    assert block_openai.attempts == ["openai"]


@pytest.mark.usefixtures("no_credentials", "anthropic_sdk")
def test_missing_anthropic_key_is_llm_unavailable() -> None:
    with pytest.raises(LLMUnavailableError, match="ANTHROPIC_API_KEY") as info:
        generator_for("claude-opus-5-5")
    assert "ant auth login" in str(info.value)


@pytest.mark.usefixtures("no_credentials", "openai_sdk")
def test_missing_openai_key_is_llm_unavailable() -> None:
    with pytest.raises(LLMUnavailableError, match="OPENAI_API_KEY"):
        generator_for("o3-mini")


@pytest.mark.usefixtures("no_credentials", "anthropic_sdk")
def test_anthropic_credentials_from_env_key_token_or_argument(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    explicit = generator_for(" claude-sonnet-5-5 ", api_key="sk-explicit")
    assert isinstance(explicit, AnthropicGenerator)
    assert explicit.model == "claude-sonnet-5-5"
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "token-test")
    assert isinstance(generator_for("claude-opus-5-5"), AnthropicGenerator)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-env")
    generator = generator_for(DEFAULT_MODEL)
    assert isinstance(generator, SpecGenerator)
    assert generator.model == DEFAULT_MODEL


@pytest.mark.usefixtures("no_credentials", "openai_sdk")
def test_openai_credentials_from_env_or_argument(monkeypatch: pytest.MonkeyPatch) -> None:
    explicit = generator_for("gpt-5", api_key="sk-explicit")
    assert isinstance(explicit, OpenAIGenerator)
    assert explicit.model == "gpt-5"
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env")
    generator = generator_for("o4-mini")
    assert isinstance(generator, SpecGenerator)
    assert generator.model == "o4-mini"


# ---------------------------------------------------------------------------
# Anthropic provider
# ---------------------------------------------------------------------------


_SERVER_SIDE_FALLBACK_MODELS = (
    "claude-opus-5-5",
    "claude-opus-5",
    "claude-sonnet-5-5",
    "claude-fable-5",
    "claude-fable-5-1",
    "claude-fable-5-2",
    "claude-mythos-5-2",
)
"""Models whose documentation says to opt into server-side refusal fallback."""


def _expected_anthropic_request(effort: str | None = "high", model: str = DEFAULT_MODEL) -> Any:
    output_config: dict[str, Any] = {
        "format": {"type": "json_schema", "schema": spec_json_schema()}
    }
    if effort is not None:
        output_config["effort"] = effort
    request: dict[str, Any] = {
        "model": model,
        "max_tokens": DEFAULT_MAX_TOKENS,
        "system": SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": build_user_prompt(REQUIREMENT, SIGNATURE)}],
        "output_config": output_config,
    }
    if model in _SERVER_SIDE_FALLBACK_MODELS:
        request["betas"] = [ANTHROPIC_FALLBACK_BETA]
        request["fallbacks"] = "default"
    return request


@pytest.mark.usefixtures("anthropic_sdk")
def test_anthropic_sends_n_independent_identical_requests() -> None:
    client, endpoint = fake_anthropic_client([claude_message(VALID_JSON)])
    generator = AnthropicGenerator(client=client)
    specs = generator.generate(REQUIREMENT, SIGNATURE, 3)
    assert len(endpoint.calls) == 3
    for call in endpoint.calls:  # no temperature/top_p/thinking: model defaults
        assert call == _expected_anthropic_request()
    assert [(s.requires, s.ensures, s.error) for s in specs] == [(*VALID_SPEC, None)] * 3
    assert ANTHROPIC_FALLBACK_BETA == "server-side-fallback-2026-07-01"


@pytest.mark.usefixtures("anthropic_sdk")
@pytest.mark.parametrize(
    ("model", "effort", "sent"),
    [
        ("claude-opus-5-5", "max", "max"),
        ("claude-opus-5-5", None, None),
        ("claude-haiku-4-5", "high", None),
        ("claude-sonnet-4-5-20250929", "high", None),
        ("claude-sonnet-5-5", "high", "high"),
    ],
)
def test_anthropic_effort_is_omitted_when_unset_or_unsupported(
    model: str, effort: Any, sent: str | None
) -> None:
    client, endpoint = fake_anthropic_client([claude_message(VALID_JSON)])
    AnthropicGenerator(model, client=client, effort=effort).generate(REQUIREMENT, SIGNATURE, 1)
    assert endpoint.calls == [_expected_anthropic_request(effort=sent, model=model)]


@pytest.mark.usefixtures("anthropic_sdk")
@pytest.mark.parametrize(
    ("model", "fallback"),
    [
        *((model, True) for model in _SERVER_SIDE_FALLBACK_MODELS),
        # Claude Haiku 5.5 has no server-side fallback (its docs: do not send
        # `fallbacks`); for older models the parameter is not documented at all.
        ("claude-haiku-5-5", False),
        ("claude-sonnet-5", False),
        ("claude-opus-4-8", False),
        ("claude-sonnet-4-6", False),
        ("claude-haiku-4-5", False),
        ("claude-3-7-sonnet-latest", False),
    ],
)
def test_anthropic_server_side_fallback_is_requested_only_where_documented(
    model: str, fallback: bool
) -> None:
    client, endpoint = fake_anthropic_client([claude_message(VALID_JSON)])
    AnthropicGenerator(model, client=client).generate(REQUIREMENT, SIGNATURE, 1)
    (call,) = endpoint.calls
    assert ("fallbacks" in call) is fallback
    assert ("betas" in call) is fallback
    assert call == _expected_anthropic_request(
        effort="high" if AnthropicGenerator(model, client=client).effort else None, model=model
    )


@pytest.mark.usefixtures("anthropic_sdk")
def test_anthropic_results_keep_request_order_and_mark_bad_samples() -> None:
    replies = [
        claude_message('{"requires": [], "ensures": ["result == 1"]}'),
        claude_message("Sorry, I am not sure what you mean."),
        claude_message("thinking done", '{"requires": [], "ensures": ["result == 3"]}'),
        claude_message('{"requires": [], "ensures": ["result == 4"]}', thinking=True),
    ]
    client, _endpoint = fake_anthropic_client(replies)
    specs = AnthropicGenerator(client=client, max_concurrency=1).generate(REQUIREMENT, SIGNATURE, 4)
    assert [s.ensures for s in specs] == [["result == 1"], [], ["result == 3"], ["result == 4"]]
    assert specs[1].error is not None
    assert specs[1].raw == "Sorry, I am not sure what you mean."
    assert specs[2].raw.startswith("thinking done{")  # all text blocks, thinking blocks skipped
    assert [s.error is None for s in specs] == [True, False, True, True]


@pytest.mark.usefixtures("anthropic_sdk")
def test_anthropic_refusal_and_truncation_become_invalid_samples() -> None:
    replies = [
        claude_message(stop_reason="refusal", category="cyber"),
        claude_message(stop_reason="refusal"),
        claude_message('{"requires": ["x > 0"], "ensures": ["res', stop_reason="max_tokens"),
        claude_message(VALID_JSON, stop_reason="max_tokens"),
    ]
    client, _endpoint = fake_anthropic_client(replies)
    specs = AnthropicGenerator(client=client, max_concurrency=1).generate(REQUIREMENT, SIGNATURE, 4)
    refused, refused_plain, truncated, complete = specs
    assert (refused.requires, refused.ensures) == ([], [])
    assert refused.error == "the model declined the request (refusal, category 'cyber')"
    assert refused_plain.error == "the model declined the request (refusal)"
    assert truncated.error is not None
    assert truncated.error.startswith(f"output truncated at max_tokens={DEFAULT_MAX_TOKENS}")
    assert truncated.raw == '{"requires": ["x > 0"], "ensures": ["res'
    assert (complete.requires, complete.ensures, complete.error) == (*VALID_SPEC, None)


@pytest.mark.usefixtures("anthropic_sdk")
def test_anthropic_sample_count_and_concurrency_validation() -> None:
    client, endpoint = fake_anthropic_client([claude_message(VALID_JSON)])
    generator = AnthropicGenerator(client=client)
    assert generator.generate(REQUIREMENT, SIGNATURE, 0) == []
    assert endpoint.calls == []
    with pytest.raises(ValueError, match="number of samples"):
        generator.generate(REQUIREMENT, SIGNATURE, -1)
    with pytest.raises(ValueError, match="max_concurrency"):
        AnthropicGenerator(client=client, max_concurrency=0)


@pytest.mark.usefixtures("anthropic_sdk")
def test_anthropic_samples_run_concurrently_up_to_the_limit() -> None:
    limit = 3
    barrier = threading.Barrier(limit, timeout=120)  # a liveness guard, not a timing assertion
    lock = threading.Lock()
    active = 0
    peak = 0

    def on_call() -> None:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        barrier.wait()  # only returns once `limit` requests are in flight together
        with lock:
            active -= 1

    client, endpoint = fake_anthropic_client([claude_message(VALID_JSON)], on_call)
    specs = AnthropicGenerator(client=client, max_concurrency=limit).generate(
        REQUIREMENT, SIGNATURE, 2 * limit
    )
    assert len(specs) == len(endpoint.calls) == 2 * limit
    assert peak == limit
    assert all(s.error is None for s in specs)


def test_anthropic_api_failure_in_one_sample_fails_the_call(anthropic_sdk: ModuleType) -> None:
    import httpx2

    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    failure = anthropic_sdk.APIConnectionError(request=request)
    client, _endpoint = fake_anthropic_client([claude_message(VALID_JSON), failure])
    with pytest.raises(LLMUnavailableError, match="Cannot reach the Anthropic API") as info:
        AnthropicGenerator(client=client, max_concurrency=1).generate(REQUIREMENT, SIGNATURE, 3)
    assert isinstance(info.value.__cause__, anthropic_sdk.APIConnectionError)


@pytest.mark.usefixtures("anthropic_sdk")
def test_real_anthropic_sdk_serialises_the_request() -> None:
    wire = Wire(200, claude_message_json(VALID_JSON))
    generator = AnthropicGenerator(client=real_anthropic(wire))
    specs = generator.generate(REQUIREMENT, SIGNATURE, 1)
    assert [(s.requires, s.ensures) for s in specs] == [VALID_SPEC]
    (request,) = wire.requests
    assert request.method == "POST"
    assert request.url.path == "/v1/messages"
    assert ANTHROPIC_FALLBACK_BETA in request.headers["anthropic-beta"]
    credentials = request.headers.get("x-api-key", "") + request.headers.get("authorization", "")
    assert "sk-test" in credentials
    body = wire.json_body()
    expected = _expected_anthropic_request()
    del expected["betas"]  # sent as the anthropic-beta header
    assert body == expected


@pytest.mark.usefixtures("anthropic_sdk")
@pytest.mark.parametrize(
    ("status", "kind", "fragment"),
    [
        (401, "authentication_error", "ANTHROPIC_API_KEY"),
        (403, "permission_error", "may not use model 'claude-opus-5-5'"),
        (404, "not_found_error", "does not serve model 'claude-opus-5-5'"),
        (429, "rate_limit_error", "rate limit"),
        (400, "invalid_request_error", "rejected the request"),
        (500, "api_error", "API error 500"),
        (529, "overloaded_error", "API error 529"),
    ],
)
def test_real_anthropic_sdk_errors_map_to_llm_unavailable(
    status: int, kind: str, fragment: str
) -> None:
    import anthropic

    wire = Wire(status, anthropic_error_body(kind, "details from the API"))
    with pytest.raises(LLMUnavailableError) as info:
        AnthropicGenerator(client=real_anthropic(wire)).generate(REQUIREMENT, SIGNATURE, 1)
    assert fragment in str(info.value)
    assert "details from the API" in str(info.value)
    assert isinstance(info.value.__cause__, anthropic.APIStatusError)
    assert len(wire.requests) == 1  # max_retries=0: exactly one attempt


@pytest.mark.usefixtures("anthropic_sdk")
def test_real_anthropic_sdk_connection_error_maps_to_llm_unavailable() -> None:
    wire = Wire(200, None, fail=True)
    with pytest.raises(LLMUnavailableError, match="check the network connection"):
        AnthropicGenerator(client=real_anthropic(wire)).generate(REQUIREMENT, SIGNATURE, 1)


# ---------------------------------------------------------------------------
# OpenAI provider
# ---------------------------------------------------------------------------


def _expected_openai_request(model: str = "gpt-5") -> Any:
    return {
        "model": model,
        "instructions": SYSTEM_PROMPT,
        "input": build_user_prompt(REQUIREMENT, SIGNATURE),
        "text": {
            "format": {
                "type": "json_schema",
                "name": SPEC_SCHEMA_NAME,
                "schema": spec_json_schema(),
                "strict": True,
            }
        },
        "max_output_tokens": DEFAULT_MAX_TOKENS,
        "store": False,
    }


@pytest.mark.usefixtures("openai_sdk")
def test_openai_sends_n_independent_identical_requests() -> None:
    client, endpoint = fake_openai_client([openai_response(VALID_JSON)])
    specs = OpenAIGenerator("o3", client=client).generate(REQUIREMENT, SIGNATURE, 2)
    assert endpoint.calls == [_expected_openai_request("o3")] * 2  # no temperature: default 1.0
    assert [(s.requires, s.ensures, s.error) for s in specs] == [(*VALID_SPEC, None)] * 2


@pytest.mark.usefixtures("openai_sdk")
def test_openai_refusal_and_truncation_become_invalid_samples() -> None:
    replies = [
        openai_response(refusal="I can't help with that."),
        openai_response(
            '{"requires": ["x > 0"], "ensures": [',
            status="incomplete",
            incomplete_reason="max_output_tokens",
        ),
        openai_response("```json\n" + VALID_JSON + "\n```"),
        openai_response("no json here"),
    ]
    client, _endpoint = fake_openai_client(replies)
    specs = OpenAIGenerator("gpt-5", client=client, max_concurrency=1).generate(
        REQUIREMENT, SIGNATURE, 4
    )
    refused, truncated, fenced, prose = specs
    assert (refused.requires, refused.ensures) == ([], [])
    assert refused.raw == "I can't help with that."
    assert refused.error == "the model declined the request (refusal: I can't help with that.)"
    assert truncated.error is not None
    assert truncated.error.startswith("output incomplete (max_output_tokens)")
    assert (fenced.requires, fenced.ensures, fenced.error) == (*VALID_SPEC, None)
    assert prose.error is not None
    assert prose.raw == "no json here"


@pytest.mark.usefixtures("openai_sdk")
def test_real_openai_sdk_serialises_the_request() -> None:
    wire = Wire(200, openai_response_json(VALID_JSON))
    specs = OpenAIGenerator("gpt-5", client=real_openai(wire)).generate(REQUIREMENT, SIGNATURE, 1)
    assert [(s.requires, s.ensures) for s in specs] == [VALID_SPEC]
    (request,) = wire.requests
    assert request.method == "POST"
    assert request.url.path == "/v1/responses"
    assert request.headers["authorization"] == "Bearer sk-test"
    assert wire.json_body() == _expected_openai_request()


@pytest.mark.usefixtures("openai_sdk")
@pytest.mark.parametrize(
    ("status", "kind", "fragment"),
    [
        (401, "invalid_api_key", "OPENAI_API_KEY"),
        (403, "permission_denied", "may not use model 'gpt-5'"),
        (404, "model_not_found", "does not serve model 'gpt-5'"),
        (429, "rate_limit_exceeded", "rate limit"),
        (400, "invalid_request_error", "rejected the request"),
        (503, "server_error", "API error 503"),
    ],
)
def test_real_openai_sdk_errors_map_to_llm_unavailable(
    status: int, kind: str, fragment: str
) -> None:
    import openai

    wire = Wire(status, openai_error_body(kind, "details from the API"))
    with pytest.raises(LLMUnavailableError) as info:
        OpenAIGenerator("gpt-5", client=real_openai(wire)).generate(REQUIREMENT, SIGNATURE, 1)
    assert fragment in str(info.value)
    assert "details from the API" in str(info.value)
    assert isinstance(info.value.__cause__, openai.APIStatusError)
    assert len(wire.requests) == 1


@pytest.mark.usefixtures("openai_sdk")
def test_real_openai_sdk_connection_error_maps_to_llm_unavailable() -> None:
    wire = Wire(200, None, fail=True)
    with pytest.raises(LLMUnavailableError, match="check the network connection"):
        OpenAIGenerator("gpt-5", client=real_openai(wire)).generate(REQUIREMENT, SIGNATURE, 1)


@pytest.mark.usefixtures("openai_sdk")
def test_providers_satisfy_the_spec_generator_protocol() -> None:
    anthropic_client, _ = fake_anthropic_client([claude_message(VALID_JSON)])
    openai_client, _ = fake_openai_client([openai_response(VALID_JSON)])
    assert isinstance(AnthropicGenerator(client=anthropic_client), SpecGenerator)
    assert isinstance(OpenAIGenerator("gpt-5", client=openai_client), SpecGenerator)


# ---------------------------------------------------------------------------
# Core modules never import the provider SDKs
# ---------------------------------------------------------------------------

_IMPORT_PROBE = r"""
import importlib, json, sys

class Blocker:
    attempts = []
    def find_spec(self, fullname, path=None, target=None):
        if fullname.partition(".")[0] in ("anthropic", "openai"):
            Blocker.attempts.append(fullname)
            raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)
        return None

block = sys.argv[1] == "block"
if block:
    sys.meta_path.insert(0, Blocker())
for module in sys.argv[2:]:
    importlib.import_module(module)
loaded = sorted(m for m in sys.modules if m.partition(".")[0] in ("anthropic", "openai"))
outcome = {"loaded": loaded, "attempts": list(Blocker.attempts)}
if block:
    from custodes.errors import LLMUnavailableError
    from custodes.llm.generator import generator_for
    try:
        generator_for("claude-opus-5-5", api_key="sk-test")
    except LLMUnavailableError as exc:
        outcome["generator_for"] = str(exc)
print(json.dumps(outcome))
"""

_CORE_MODULES = ("custodes", "custodes.llm", "custodes.llm.generator")
_APPLICATION_MODULES = ("custodes.api", "custodes.cli", "custodes.mcp_server")


def _probe_imports(modules: Sequence[str], *, block: bool) -> dict[str, Any]:
    completed = subprocess.run(
        [sys.executable, "-c", _IMPORT_PROBE, "block" if block else "allow", *modules],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
    )
    assert completed.returncode == 0, completed.stderr[-4000:]
    outcome: dict[str, Any] = json.loads(completed.stdout.strip().splitlines()[-1])
    return outcome


def _module_file(module: str) -> Path:
    return REPO_ROOT / "src" / Path(*module.split(".")).with_suffix(".py")


@pytest.mark.parametrize("module", _CORE_MODULES + _APPLICATION_MODULES)
def test_importing_custodes_modules_does_not_import_llm_sdks(module: str) -> None:
    if module in _APPLICATION_MODULES and not _module_file(module).exists():
        pytest.skip(f"{module} is not part of the tree yet")
    outcome = _probe_imports([module], block=False)  # both SDKs are importable here
    assert outcome["loaded"] == []


@pytest.mark.parametrize("module", _CORE_MODULES + _APPLICATION_MODULES)
def test_custodes_modules_import_without_the_llm_sdks(module: str) -> None:
    if module in _APPLICATION_MODULES and not _module_file(module).exists():
        pytest.skip(f"{module} is not part of the tree yet")
    outcome = _probe_imports([module], block=True)
    assert outcome["attempts"] == []  # nothing even tried to import them
    assert outcome["loaded"] == []
    assert INSTALL_HINT in outcome["generator_for"]
