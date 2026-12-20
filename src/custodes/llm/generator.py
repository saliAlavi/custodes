"""Optional multi-sample spec generation for ``custodes disambiguate`` (SPECS.md §8.1).

A :class:`SpecGenerator` turns an English requirement plus a Python signature into
``n`` independently sampled candidate specifications (:class:`GeneratedSpec`).
:func:`custodes.api.disambiguate` then filters them with Engine 1 and clusters
them with Engine 3, so disagreement between the samples exposes ambiguity in the
requirement.

Providers are chosen by model-name prefix (:data:`PROVIDERS`): ``claude`` uses the
official ``anthropic`` SDK (Messages API), ``gpt``/``o1``/``o3``/``o4`` the official
``openai`` SDK (Responses API).  Both packages belong to the optional ``[llm]``
extra and are imported lazily inside the provider classes only, so importing this
module (or ``custodes``, ``custodes.api``, ``custodes.cli``) works without them
and without API keys; every core command stays offline.

Sampling and determinism:

* ``generate(requirement, signature, n)`` sends ``n`` independent requests with the
  same prompt (at most ``max_concurrency`` at a time) instead of one request asking
  for ``n`` candidates: a model asked for several candidates at once coordinates
  them, which hides exactly the disagreement Engine 3 is meant to find.  Results
  keep the submission order.
* Diversity comes from the provider's default sampling.  No temperature is sent:
  current Claude models reject sampling parameters, and OpenAI's default
  temperature is already 1.0 (reasoning models accept no other value).
* Neither API offers reproducible seeds, so LLM sampling is **not deterministic**:
  two runs can return different candidates.  Everything after generation (parsing,
  Engines 1 and 3) is deterministic for a given set of candidates.

Request settings (Anthropic): :data:`DEFAULT_MODEL` is ``claude-opus-5-5``.  Every
request asks for structured JSON output (``output_config.format``) with effort
``high`` (omitted for older models that reject ``effort``); thinking is left at the
model default (adaptive on Claude 5-family models).  Requests go through the beta
Messages endpoint.  For the models in :data:`SERVER_SIDE_FALLBACK_PREFIXES` (Claude
Fable/Mythos 5.x, Opus 5 and 5.5, Sonnet 5.5) they opt into server-side refusal
fallback (``fallbacks="default"``, beta ``server-side-fallback-2026-07-01``): when
the model declines for policy reasons, the API retries on Anthropic's recommended
fallback model.  Other models get neither the parameter nor the beta flag (Claude
Haiku 5.5 has no server-side fallback; older models do not document it), so a
refusal there is an invalid sample.  OpenAI requests use strict
JSON-schema structured output and ``store=False``.

Robust parsing: :func:`parse_generated_spec` takes the first JSON object with a
``requires`` or ``ensures`` key anywhere in the text (code fences and prose
around it are ignored; trailing commas are tolerated).  A sample that cannot be
parsed, was refused, or was truncated becomes ``GeneratedSpec(requires=[],
ensures=[], raw=<text>, error=<why>)`` so the caller can record it as invalid;
:meth:`SpecGenerator.generate` never raises for a bad sample.  Failures that
affect every sample (missing package or credentials, rejected key, unknown model,
network errors, rate limits after the SDK's retries) raise
:class:`~custodes.errors.LLMUnavailableError` with an actionable message.
"""

from __future__ import annotations

import importlib
import json
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from custodes.errors import LLMUnavailableError

if TYPE_CHECKING:
    from anthropic import Anthropic
    from anthropic.types.beta import BetaMessage, BetaOutputConfigParam
    from openai import OpenAI
    from openai.types.responses import Response, ResponseTextConfigParam

__all__ = [
    "ANTHROPIC_FALLBACK_BETA",
    "DEFAULT_EFFORT",
    "DEFAULT_MAX_CONCURRENCY",
    "DEFAULT_MAX_TOKENS",
    "DEFAULT_MODEL",
    "INSTALL_HINT",
    "PROMPT_EXAMPLES",
    "PROVIDERS",
    "SERVER_SIDE_FALLBACK_PREFIXES",
    "SPEC_SCHEMA_NAME",
    "SYSTEM_PROMPT",
    "AnthropicGenerator",
    "Effort",
    "GeneratedSpec",
    "OpenAIGenerator",
    "ProviderFactory",
    "SpecGenerator",
    "build_user_prompt",
    "generator_for",
    "parse_generated_spec",
    "provider_for",
    "spec_json_schema",
]

DEFAULT_MODEL: Final = "claude-opus-5-5"
"""Model used by ``custodes disambiguate`` when ``--model`` is not given."""

DEFAULT_MAX_TOKENS: Final = 16_000
"""Output-token cap per request (thinking included); ample for one JSON spec."""

Effort = Literal["low", "medium", "high", "xhigh", "max"]
"""Anthropic ``output_config.effort`` levels."""

DEFAULT_EFFORT: Final[Effort] = "high"
"""Writing a precise spec is intelligence-sensitive work, so effort is raised from
Claude Opus 5.5's default (``medium``)."""

DEFAULT_MAX_CONCURRENCY: Final = 4
"""Most requests in flight at once for one :meth:`SpecGenerator.generate` call."""

ANTHROPIC_FALLBACK_BETA: Final = "server-side-fallback-2026-07-01"
"""Beta flag for ``fallbacks="default"`` (server-side retry of policy refusals)."""

SERVER_SIDE_FALLBACK_PREFIXES: Final = (
    "claude-fable-5",
    "claude-mythos-5",
    "claude-opus-5",
    "claude-sonnet-5-5",
)
"""Claude models whose documentation says to opt into server-side refusal fallback.

Other models are sent no ``fallbacks`` parameter and no beta flag: Claude Haiku 5.5
has no server-side fallback (its documentation says not to send the parameter),
and for older models the parameter is not documented."""

SPEC_SCHEMA_NAME: Final = "custodes_spec"
"""Name of the JSON schema in OpenAI structured-output requests."""

INSTALL_HINT: Final = (
    "pip install 'custodes[llm]' (or uv tool install 'custodes[llm]'; "
    "in a Custodes checkout, uv sync --extra llm)"
)
"""How to install the optional provider packages, for each way of installing Custodes.

Custodes is published on PyPI (ADR 0018), so the hint names the extra for a pip
or uv tool installation first and the checkout form last.
"""

_LEGACY_NO_EFFORT_PREFIXES: Final = (
    "claude-2",
    "claude-3",
    "claude-instant",
    "claude-haiku-4-5",
    "claude-sonnet-4-5",
    "claude-sonnet-4-0",
    "claude-sonnet-4-2",
    "claude-opus-4-0",
    "claude-opus-4-1",
    "claude-opus-4-2",
)
"""Claude models that reject ``output_config.effort`` (it is omitted for them)."""


# ---------------------------------------------------------------------------
# Result model and provider protocol
# ---------------------------------------------------------------------------


class GeneratedSpec(BaseModel):
    """One sampled candidate specification.

    Attributes:
        requires: Precondition clauses (Python expressions over the parameters).
        ensures: Postcondition clauses (may also use ``result``).
        raw: The model's text output, verbatim.
        error: Why the sample yielded no clauses (unparsable output, refusal,
            truncation); ``None`` when ``raw`` held a well-formed spec.  A sample
            with an error always has empty ``requires`` and ``ensures``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    requires: list[str]
    ensures: list[str]
    raw: str
    error: str | None = None


@runtime_checkable
class SpecGenerator(Protocol):
    """Generates independent candidate specs for a requirement (ARCHITECTURE §4.8)."""

    model: str

    def generate(self, requirement: str, signature: str, n: int) -> list[GeneratedSpec]:
        """Return ``n`` independently sampled candidates, in request order.

        Unusable samples are returned with ``error`` set rather than raised.

        Raises:
            LLMUnavailableError: when the provider cannot be used at all.
            ValueError: if ``n`` is negative.
        """
        ...


class ProviderFactory(Protocol):
    """Constructor signature shared by the provider classes in :data:`PROVIDERS`."""

    def __call__(self, model: str, *, api_key: str | None = None) -> SpecGenerator:
        """Create a generator for ``model``."""
        ...


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

PROMPT_EXAMPLES: Final[tuple[tuple[str, str, str], ...]] = (
    (
        "Clamp x into the closed range [lo, hi].",
        "def clamp(x: int, lo: int, hi: int) -> int",
        '{"requires": ["lo <= hi"], "ensures": ["lo <= result <= hi", '
        '"implies(lo <= x <= hi, result == x)", "implies(x < lo, result == lo)", '
        '"implies(x > hi, result == hi)"]}',
    ),
    (
        "Return the index of the first negative number in xs, or -1 if there is none.",
        "def first_negative(xs: list[int]) -> int",
        '{"requires": [], "ensures": ["-1 <= result < len(xs)", '
        '"implies(result >= 0, xs[result] < 0)", '
        '"forall(\\"i\\", 0, result if result >= 0 else len(xs), xs[i] >= 0)"]}',
    ),
)
"""``(requirement, signature, answer)`` worked examples shown in :data:`SYSTEM_PROMPT`."""

_GRAMMAR = """\
You write formal specifications of Python functions in the Custodes contract language.

A specification has preconditions ("requires") and postconditions ("ensures"). Each clause \
is one Python expression that evaluates to a bool, and all clauses of a list must hold \
together.
- requires clauses may use the function's parameters.
- ensures clauses may use the parameters and `result`, the function's return value.
- Parameters have the types in the signature: int, float, bool, str, or list[T] with T one of \
int, float, bool, str.

Clause grammar (the checker rejects anything else):
- Literals: integers, floats, True, False, and string literals.
- Names: the parameters, `result` (ensures only), and quantifier variables.
- Arithmetic: + - * / // % on numbers, unary - and +, and x ** k where k is an integer \
literal from 0 to 16. + also concatenates two str values or two lists.
- Comparisons: == != < <= > >=, including chains such as 0 <= i < len(xs). `in` and \
`not in` test substring (str) or element (list) membership.
- Logic: and, or, not, and the functions implies(a, b), iff(a, b), xor(a, b) on bool operands.
- Conditional expression: a if cond else b.
- Indexing: xs[i] or s[i] with an int index (negative indices count from the end). No slices.
- Quantifiers over an integer range: forall("i", lo, hi, body) and exists("i", lo, hi, body). \
The first argument is the variable name as a string literal; the variable ranges over \
lo <= i < hi (hi is exclusive); lo and hi are int expressions; body is a bool expression \
that may use the variable. The name must differ from the parameters and `result`.
- Built-in functions: abs(x); min(a, b, ...) and max(a, b, ...) with at least two numeric \
arguments; len(s); int(x); float(x); bool(x).

Not allowed: any other function call (for example sum, all, any, sorted, range, isinstance), \
method calls and attribute access (xs.count(0), s.upper()), comprehensions and generator \
expressions, lambda, slices (xs[1:]), list, tuple, set and dict literals, keyword arguments, \
`is`, assignment expressions, and statements.

Semantics: clauses follow Python semantics (// and % round toward negative infinity, / is \
true division). A clause whose evaluation would raise (division by zero, index out of range) \
counts as false, so guard partial operations, for example implies(len(xs) > 0, \
result >= xs[0]).

Write the specification the requirement describes, as precisely as you can:
- requires: only the conditions the requirement places on valid inputs (an empty list when \
every input of the declared types is valid).
- ensures: the relation between the inputs and `result` that every correct implementation \
must satisfy. Pin the result down as far as the requirement determines it. Where the \
requirement is silent or ambiguous, choose the reading you find most natural and specify it \
exactly.
- Avoid clauses that are always true and preconditions that no input satisfies.

Answer with exactly one JSON object and nothing else:
{"requires": ["<clause>", ...], "ensures": ["<clause>", ...]}
"""


def _render_examples() -> str:
    parts = []
    for requirement, signature, answer in PROMPT_EXAMPLES:
        parts.append(
            f"<example>\nRequirement: {requirement}\nSignature: {signature}\n"
            f"Answer: {answer}\n</example>"
        )
    return "\n".join(parts)


SYSTEM_PROMPT: Final = f"{_GRAMMAR}\nExamples:\n{_render_examples()}\n"
"""System prompt: the clause grammar, the task, the output format and two examples."""


def build_user_prompt(requirement: str, signature: str) -> str:
    """Return the user message asking for one spec of ``signature`` meeting ``requirement``.

    Example:
        >>> "def f(x: int) -> int" in build_user_prompt("Return x.", "def f(x: int) -> int")
        True
    """
    return (
        f"<requirement>\n{requirement.strip()}\n</requirement>\n"
        f"<signature>\n{signature.strip()}\n</signature>\n"
        "Write one specification of this function as a JSON object "
        '{"requires": [...], "ensures": [...]}.'
    )


def spec_json_schema() -> dict[str, object]:
    """Return (a fresh copy of) the JSON schema of a generated spec."""
    clause_list = {"type": "array", "items": {"type": "string"}}
    return {
        "type": "object",
        "properties": {"requires": dict(clause_list), "ensures": dict(clause_list)},
        "required": ["requires", "ensures"],
        "additionalProperties": False,
    }


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

_SPEC_KEYS: Final = ("requires", "ensures")
_NO_SPEC_OBJECT: Final = 'no JSON object with a "requires" or "ensures" key in the output'


def parse_generated_spec(text: str) -> GeneratedSpec:
    """Parse a model's output into a :class:`GeneratedSpec`; never raises.

    The first JSON object that has a ``requires`` or ``ensures`` key is used, wherever
    it is in ``text`` (prose and code fences around it are ignored).  A missing key or
    ``null`` means no clauses, a single string means one clause; clauses are stripped
    and empty ones dropped.  Anything else (no such object, invalid JSON, a field
    that is not a list of strings) gives empty clause lists and ``error`` set.

    Example:
        >>> parse_generated_spec('Sure:\\n```json\\n{"requires": [], "ensures": ["result >= 0"]}\\n```')
        GeneratedSpec(requires=[], ensures=['result >= 0'], raw='Sure:\\n```json\\n{"requires": [], "ensures": ["result >= 0"]}\\n```', error=None)
        >>> parse_generated_spec("I cannot help with that.").error
        'no JSON object with a "requires" or "ensures" key in the output'
    """
    obj = _first_spec_object(text)
    if obj is None:
        return _failed(text, _NO_SPEC_OBJECT)
    try:
        requires = _clause_list(obj, "requires")
        ensures = _clause_list(obj, "ensures")
    except ValueError as exc:
        return _failed(text, str(exc))
    return GeneratedSpec(requires=requires, ensures=ensures, raw=text)


def _failed(raw: str, error: str) -> GeneratedSpec:
    return GeneratedSpec(requires=[], ensures=[], raw=raw, error=error)


def _first_spec_object(text: str) -> dict[str, Any] | None:
    candidates = [text]
    repaired = _drop_trailing_commas(text)
    if repaired != text:
        candidates.append(repaired)
    decoder = json.JSONDecoder()
    for candidate in candidates:
        start = candidate.find("{")
        while start != -1:
            try:
                value, _end = decoder.raw_decode(candidate, start)
            except (ValueError, RecursionError):
                value = None
            if isinstance(value, dict) and any(key in value for key in _SPEC_KEYS):
                return value
            start = candidate.find("{", start + 1)
    return None


def _drop_trailing_commas(text: str) -> str:
    """Remove commas directly before ``]`` or ``}`` outside JSON strings."""
    out: list[str] = []
    in_string = False
    escaped = False
    length = len(text)
    for index, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == ",":
            ahead = index + 1
            while ahead < length and text[ahead] in " \t\r\n":
                ahead += 1
            if ahead < length and text[ahead] in "]}":
                continue
        out.append(char)
    return "".join(out)


def _json_type(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, str):
        return "a string"
    if isinstance(value, list):
        return "an array"
    return "an object"


def _clause_list(obj: Mapping[str, Any], key: str) -> list[str]:
    value = obj.get(key)
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise ValueError(f'"{key}" must be a list of strings, got {_json_type(value)}')
    clauses: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError(f'"{key}" must contain only strings, got {_json_type(item)}')
        clause = item.strip()
        if clause:
            clauses.append(clause)
    return clauses


# ---------------------------------------------------------------------------
# Shared provider helpers
# ---------------------------------------------------------------------------


def _require_package(package: str) -> None:
    """Import ``package`` or raise :class:`LLMUnavailableError` with the install hint."""
    try:
        importlib.import_module(package)
    except ImportError as exc:
        raise LLMUnavailableError(
            f"The `{package}` package is not available ({exc}). LLM-backed commands "
            f"(`custodes disambiguate`, `custodes bench --model`) need the optional "
            f"extra: {INSTALL_HINT}"
        ) from exc


def _check_sample_count(n: int) -> None:
    if n < 0:
        raise ValueError(f"the number of samples must be >= 0, got {n}")


def _check_concurrency(max_concurrency: int) -> int:
    if max_concurrency < 1:
        raise ValueError(f"max_concurrency must be >= 1, got {max_concurrency}")
    return max_concurrency


def _draw_samples(
    n: int, max_concurrency: int, draw: Callable[[], GeneratedSpec]
) -> list[GeneratedSpec]:
    """Run ``draw`` ``n`` times (at most ``max_concurrency`` at once), in submission order."""
    if n <= 1 or max_concurrency == 1:
        return [draw() for _ in range(n)]
    with ThreadPoolExecutor(
        max_workers=min(n, max_concurrency), thread_name_prefix="custodes-llm"
    ) as pool:
        futures: list[Future[GeneratedSpec]] = [pool.submit(draw) for _ in range(n)]
        try:
            return [future.result() for future in futures]
        except BaseException:
            for future in futures:
                future.cancel()
            raise


def _accepts_effort(model: str) -> bool:
    return not model.startswith(_LEGACY_NO_EFFORT_PREFIXES)


def _has_server_side_fallback(model: str) -> bool:
    return model.startswith(SERVER_SIDE_FALLBACK_PREFIXES)


# ---------------------------------------------------------------------------
# Anthropic
# ---------------------------------------------------------------------------


def _anthropic_client(api_key: str | None) -> Anthropic:
    _require_package("anthropic")
    import anthropic

    try:
        client = anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()
    except anthropic.AnthropicError as exc:
        raise LLMUnavailableError(f"Cannot configure the Anthropic client: {exc}") from exc
    if client.api_key is None and client.auth_token is None and client.credentials is None:
        raise LLMUnavailableError(
            "No Anthropic credentials found: set the ANTHROPIC_API_KEY environment variable "
            "(or sign in with `ant auth login`) to use Claude models."
        )
    return client


class AnthropicGenerator:
    """:class:`SpecGenerator` backed by the Claude Messages API (official ``anthropic`` SDK).

    Args:
        model: Claude model id, e.g. :data:`DEFAULT_MODEL`.
        api_key: Explicit API key; by default the SDK resolves credentials
            (``ANTHROPIC_API_KEY``, ``ANTHROPIC_AUTH_TOKEN`` or an ``ant auth login`` profile).
        client: A pre-built client (tests inject a fake here); skips credential lookup.
        max_tokens: Output-token cap per request.
        effort: ``output_config.effort``; ``None`` (and older models) use the model default.
        max_concurrency: Most requests in flight at once.

    Raises:
        LLMUnavailableError: if the ``anthropic`` package or credentials are missing.
    """

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        *,
        api_key: str | None = None,
        client: Anthropic | None = None,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        effort: Effort | None = DEFAULT_EFFORT,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    ) -> None:
        self.model = model
        self.max_tokens = max_tokens
        self.effort: Effort | None = effort if _accepts_effort(model) else None
        self.max_concurrency = _check_concurrency(max_concurrency)
        if client is None:
            client = _anthropic_client(api_key)
        else:
            _require_package("anthropic")
        self._client = client

    def generate(self, requirement: str, signature: str, n: int) -> list[GeneratedSpec]:
        """Return ``n`` candidates from ``n`` independent Messages API requests.

        Raises:
            LLMUnavailableError: on API errors (credentials, model, network, rate limits).
            ValueError: if ``n`` is negative.
        """
        _check_sample_count(n)
        prompt = build_user_prompt(requirement, signature)
        return _draw_samples(n, self.max_concurrency, lambda: self._sample(prompt))

    def _sample(self, prompt: str) -> GeneratedSpec:
        import anthropic

        output_config: BetaOutputConfigParam = {
            "format": {"type": "json_schema", "schema": spec_json_schema()}
        }
        if self.effort is not None:
            output_config["effort"] = self.effort
        try:
            if _has_server_side_fallback(self.model):
                response = self._client.beta.messages.create(
                    model=self.model,
                    max_tokens=self.max_tokens,
                    system=SYSTEM_PROMPT,
                    messages=[{"role": "user", "content": prompt}],
                    output_config=output_config,
                    betas=[ANTHROPIC_FALLBACK_BETA],
                    fallbacks="default",
                )
            else:
                response = self._client.beta.messages.create(
                    model=self.model,
                    max_tokens=self.max_tokens,
                    system=SYSTEM_PROMPT,
                    messages=[{"role": "user", "content": prompt}],
                    output_config=output_config,
                )
        except anthropic.AuthenticationError as exc:
            raise LLMUnavailableError(
                f"Anthropic rejected the credentials ({exc.message}); set a valid "
                "ANTHROPIC_API_KEY (or run `ant auth login`)."
            ) from exc
        except anthropic.PermissionDeniedError as exc:
            raise LLMUnavailableError(
                f"The Anthropic credentials may not use model {self.model!r} ({exc.message})."
            ) from exc
        except anthropic.NotFoundError as exc:
            raise LLMUnavailableError(
                f"Anthropic does not serve model {self.model!r} ({exc.message}); pass a "
                f"current model id such as {DEFAULT_MODEL!r}."
            ) from exc
        except anthropic.RateLimitError as exc:
            raise LLMUnavailableError(
                f"Anthropic rate limit still exceeded after retries ({exc.message}); try "
                "again later or request fewer samples."
            ) from exc
        except anthropic.BadRequestError as exc:
            raise LLMUnavailableError(
                f"Anthropic rejected the request for model {self.model!r} ({exc.message})."
            ) from exc
        except anthropic.APIStatusError as exc:
            raise LLMUnavailableError(
                f"Anthropic API error {exc.status_code} ({exc.message}); try again later."
            ) from exc
        except anthropic.APIConnectionError as exc:
            raise LLMUnavailableError(
                f"Cannot reach the Anthropic API ({exc.message}); check the network connection."
            ) from exc
        except anthropic.AnthropicError as exc:
            raise LLMUnavailableError(f"Anthropic request failed: {exc}") from exc
        return self._result(response)

    def _result(self, response: BetaMessage) -> GeneratedSpec:
        text = "".join(block.text for block in response.content if block.type == "text")
        if response.stop_reason == "refusal":
            details = response.stop_details
            category = details.category if details is not None else None
            reason = f", category {category!r}" if category else ""
            return _failed(text, f"the model declined the request (refusal{reason})")
        spec = parse_generated_spec(text)
        if spec.error is not None and response.stop_reason == "max_tokens":
            return _failed(text, f"output truncated at max_tokens={self.max_tokens}: {spec.error}")
        return spec


# ---------------------------------------------------------------------------
# OpenAI
# ---------------------------------------------------------------------------


def _openai_client(api_key: str | None) -> OpenAI:
    _require_package("openai")
    import openai

    try:
        return openai.OpenAI(api_key=api_key) if api_key else openai.OpenAI()
    except openai.OpenAIError as exc:
        raise LLMUnavailableError(
            "No usable OpenAI credentials: set the OPENAI_API_KEY environment variable "
            f"to use OpenAI models ({exc})."
        ) from exc


class OpenAIGenerator:
    """:class:`SpecGenerator` backed by the OpenAI Responses API (official ``openai`` SDK).

    Args:
        model: OpenAI model id (``gpt-*``, ``o1*``, ``o3*``, ``o4*``).
        api_key: Explicit API key; by default ``OPENAI_API_KEY``.
        client: A pre-built client (tests inject a fake here); skips credential lookup.
        max_output_tokens: Output-token cap per request (reasoning included).
        max_concurrency: Most requests in flight at once.

    Raises:
        LLMUnavailableError: if the ``openai`` package or the API key is missing.
    """

    def __init__(
        self,
        model: str,
        *,
        api_key: str | None = None,
        client: OpenAI | None = None,
        max_output_tokens: int = DEFAULT_MAX_TOKENS,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    ) -> None:
        self.model = model
        self.max_output_tokens = max_output_tokens
        self.max_concurrency = _check_concurrency(max_concurrency)
        if client is None:
            client = _openai_client(api_key)
        else:
            _require_package("openai")
        self._client = client

    def generate(self, requirement: str, signature: str, n: int) -> list[GeneratedSpec]:
        """Return ``n`` candidates from ``n`` independent Responses API requests.

        Raises:
            LLMUnavailableError: on API errors (credentials, model, network, rate limits).
            ValueError: if ``n`` is negative.
        """
        _check_sample_count(n)
        prompt = build_user_prompt(requirement, signature)
        return _draw_samples(n, self.max_concurrency, lambda: self._sample(prompt))

    def _sample(self, prompt: str) -> GeneratedSpec:
        import openai

        text_config: ResponseTextConfigParam = {
            "format": {
                "type": "json_schema",
                "name": SPEC_SCHEMA_NAME,
                "schema": spec_json_schema(),
                "strict": True,
            }
        }
        try:
            response = self._client.responses.create(
                model=self.model,
                instructions=SYSTEM_PROMPT,
                input=prompt,
                text=text_config,
                max_output_tokens=self.max_output_tokens,
                store=False,
            )
        except openai.AuthenticationError as exc:
            raise LLMUnavailableError(
                f"OpenAI rejected the API key ({exc.message}); set a valid OPENAI_API_KEY."
            ) from exc
        except openai.PermissionDeniedError as exc:
            raise LLMUnavailableError(
                f"The OpenAI API key may not use model {self.model!r} ({exc.message})."
            ) from exc
        except openai.NotFoundError as exc:
            raise LLMUnavailableError(
                f"OpenAI does not serve model {self.model!r} ({exc.message})."
            ) from exc
        except openai.RateLimitError as exc:
            raise LLMUnavailableError(
                f"OpenAI rate limit still exceeded after retries ({exc.message}); try again "
                "later or request fewer samples."
            ) from exc
        except openai.BadRequestError as exc:
            raise LLMUnavailableError(
                f"OpenAI rejected the request for model {self.model!r} ({exc.message})."
            ) from exc
        except openai.APIStatusError as exc:
            raise LLMUnavailableError(
                f"OpenAI API error {exc.status_code} ({exc.message}); try again later."
            ) from exc
        except openai.APIConnectionError as exc:
            raise LLMUnavailableError(
                f"Cannot reach the OpenAI API ({exc.message}); check the network connection."
            ) from exc
        except openai.OpenAIError as exc:
            raise LLMUnavailableError(f"OpenAI request failed: {exc}") from exc
        return self._result(response)

    def _result(self, response: Response) -> GeneratedSpec:
        texts: list[str] = []
        refusals: list[str] = []
        for item in response.output:
            if item.type == "message":
                for part in item.content:
                    if part.type == "output_text":
                        texts.append(part.text)
                    elif part.type == "refusal":
                        refusals.append(part.refusal)
        text = "".join(texts)
        if refusals and not text.strip():
            refusal = " ".join(refusals)
            return _failed(refusal, f"the model declined the request (refusal: {refusal})")
        spec = parse_generated_spec(text)
        details = response.incomplete_details
        if spec.error is not None and response.status == "incomplete" and details is not None:
            reason = details.reason or "unknown reason"
            return _failed(text, f"output incomplete ({reason}): {spec.error}")
        return spec


# ---------------------------------------------------------------------------
# Provider table
# ---------------------------------------------------------------------------

PROVIDERS: Final[Mapping[str, ProviderFactory]] = MappingProxyType(
    {
        "claude": AnthropicGenerator,
        "gpt": OpenAIGenerator,
        "o1": OpenAIGenerator,
        "o3": OpenAIGenerator,
        "o4": OpenAIGenerator,
    }
)
"""Model-name prefix -> provider class.  A model matches a prefix when it equals it
or starts with ``<prefix>-`` (``claude-opus-5-5``, ``gpt-5``, ``o3``, ``o4-mini``)."""


def provider_for(model: str) -> ProviderFactory:
    """Return the provider class for ``model`` (no SDK import, no credential check).

    Raises:
        LLMUnavailableError: if no prefix in :data:`PROVIDERS` matches.

    Example:
        >>> provider_for("claude-opus-5-5").__name__
        'AnthropicGenerator'
    """
    name = model.strip()
    for prefix in sorted(PROVIDERS, key=len, reverse=True):
        if name == prefix or name.startswith(prefix + "-"):
            return PROVIDERS[prefix]
    supported = ", ".join(f"'{prefix}'" for prefix in PROVIDERS)
    raise LLMUnavailableError(
        f"No LLM provider for model {model!r}: supported model-name prefixes are "
        f"{supported} (for example {DEFAULT_MODEL!r})."
    )


def generator_for(model: str, *, api_key: str | None = None) -> SpecGenerator:
    """Return a ready :class:`SpecGenerator` for ``model``, chosen by name prefix.

    Args:
        model: Model id, e.g. :data:`DEFAULT_MODEL` or ``"gpt-5"``.
        api_key: Explicit API key; by default the provider's environment variable.

    Raises:
        LLMUnavailableError: for an unknown prefix, a missing provider package
            (:data:`INSTALL_HINT`) or missing credentials.
    """
    factory = provider_for(model)
    return factory(model.strip(), api_key=api_key)
