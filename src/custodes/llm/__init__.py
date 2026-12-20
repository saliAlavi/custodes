"""Optional LLM-backed spec generation for ``custodes disambiguate``.

Importing this package never imports ``anthropic`` or ``openai``: the provider
classes in :mod:`custodes.llm.generator` import them lazily, when a generator is
created.  Without the ``[llm]`` extra (``pip install 'custodes[llm]'``, or ``uv sync
--extra llm`` in a Custodes checkout) or without an API key, :func:`generator_for`
raises :class:`~custodes.errors.LLMUnavailableError`.
"""

from custodes.llm.generator import (
    DEFAULT_MODEL,
    PROVIDERS,
    AnthropicGenerator,
    GeneratedSpec,
    OpenAIGenerator,
    SpecGenerator,
    generator_for,
    parse_generated_spec,
    provider_for,
)

__all__ = [
    "DEFAULT_MODEL",
    "PROVIDERS",
    "AnthropicGenerator",
    "GeneratedSpec",
    "OpenAIGenerator",
    "SpecGenerator",
    "generator_for",
    "parse_generated_spec",
    "provider_for",
]
