# ADR 0013: Interface decisions for the CLI, SARIF output and LLM generator (Phase 5)

## Context
Phase 5 (SPECS.md §8.1 and §9) adds the user-facing layer:
- `api.py`, the use cases;
- `reporting/terminal.py` and `reporting/sarif.py`;
- `llm/generator.py`, the optional `[llm]` providers;
- `cli.py`, the Typer app with `audit`, `diff`, `disambiguate`, `bench` and `mcp`;
- the examples and the GitHub workflow example.

SPECS.md fixes the commands and the meaning of exit code 0/1 for `audit`. Many cases are left open,
such as an input that does not load, a report that cannot be printed, or an LLM sample that is
useless. An adversarial review of Phase 5 confirmed 13 defects of this kind, and all were fixed
with tests. The lead's own review found three more: a made-up SARIF `informationUri`,
unconditional refusal-fallback parameters, and LLM SDK floors that admit versions the code cannot
run on. This ADR records the decisions that change what a user or a CI system sees.

## Decision
1. **Exit codes for every command.** The codes are 0 = passed, 1 = findings (the gate failed),
   2 = usage, load or internal error (`cli.EXIT_*`).
   - `audit`:
     - exits 1 exactly when `AuditReport.passed` is false, with the reasons in ADR 0009 and
       ADR 0011 §5;
     - exits 2 when nothing was audited, because every input failed to load or `--fn` matched
       nothing.
   - `diff`: exits 1 when the specs are not proved equivalent (an `UNKNOWN` comparison is not
     equivalence).
   - `disambiguate` (not specified in SPECS):
     - exits 0 only when at least one candidate is valid and all valid candidates form one
       semantic cluster;
     - exits 1 when they disagree or none is valid;
     - exits 2 when the LLM is unavailable (no package, no credentials, API error).
   - `bench --model`: prints the report first. Then it exits 2 if any task could not be generated
     or scored, because that task's mean silently counts as 0.0 and the run is not a valid
     measurement.
   - Any unexpected exception prints its traceback, then an `internal error: … this is a bug`
     line, and exits 2. Exit 1 must never
     mean anything but "the gate failed", so CI cannot mistake a crash for a verdict.
2. **Load errors are findings, not strings.** A file that does not exist, cannot be read or does
   not parse becomes a CRITICAL `UNSUPPORTED_SPEC` finding in `AuditReport.errors`, with message
   `path:line: …`. The functions that did load are still audited. This supersedes the plain
   string list sketched in ARCHITECTURE §4.7. A finding has a location and a rule, so it shows up
   in SARIF and fails the gate.
3. **The JSON verdict.** `audit --format json` writes the report's fields followed by `passed`
   and `failure_reasons` (ADR 0009). These are computed properties, so `model_dump` alone would
   leave them out.
4. **Values Python cannot print.** An `int` with more decimal digits than
   `sys.get_int_max_str_digits()` makes `repr`/`json.dumps` raise. Everywhere a witness or result
   value is shown (terminal, JSON, SARIF, finding messages), such an int is written as
   `"<int with N decimal digits>"` (`reporting.models.value_repr`/`int_too_long`). JSON and SARIF
   are therefore lossy for such values, and a JSON reader gets a string in place of a number.
   Non-finite floats become `null`, as pydantic does.
5. **Output that cannot be encoded.** The CLI streams use `backslashreplace` when they were
   strict, and JSON falls back to `\u` escapes. This covers an ASCII/Latin-1 locale, and a file
   name that is not UTF-8 (lone surrogates). `--output` files are UTF-8 and use
   `backslashreplace`. A report is never cut off by `UnicodeEncodeError`.
6. **Input hygiene.** Adapters open files with `O_NONBLOCK` and read only regular files
   (`adapters.base.read_bytes`), so a FIFO named on the command line cannot hang the audit. A
   directory walk does not follow symbolic links to directories, so a link loop terminates.
7. **Option bounds.** `--timeout-ms` is limited to `1..2**32-1` and `--seed` to `0..2**32-1`
   (`config.MAX_TIMEOUT_MS`, `config.MAX_SEED`), because Z3 stores both as unsigned 32-bit values
   and silently ignores out-of-range ones. The CLI requires `--max-mutants >= 1`.
   `AuditConfig.max_mutants = 0` is still allowed in the library, where it means "skip
   Engine 2". A zero from the command line would let `audit` pass without any mutation analysis,
   which is not a meaningful CI setting.
8. **`--output` picks the format from its suffix.** When `--format` is not given, the suffix
   decides: `.sarif` → SARIF, `.json` → JSON, anything else → terminal text. So
   `--output report.sarif`, the example in SPECS §8.1, writes SARIF. An explicit `--format`
   always wins.
9. **SARIF `tool.driver.informationUri`.** The value is the home page declared in the installed
   package's metadata (`Project-URL: Homepage, …` or `Home-page`, http(s) only). When none is
   declared, the property is left out; it is optional in SARIF 2.1.0. The Phase 5 build had a
   guessed GitHub URL there. That repository is not known to exist, so it was removed rather than
   kept as a placeholder. `pyproject.toml` declares no project URL today, so the property is
   currently absent.
10. **LLM generator.**
    - **Default model.** The default model is `claude-opus-5-5`, not the `claude-sonnet-4-5` shown
      in SPECS §8.1. It is the current default Claude model, and Sonnet 4.5 rejects `effort`.
      `--model` still accepts any id; the provider is chosen by model-name prefix.
    - **Request.** Anthropic requests use structured output (`output_config.format` with the
      spec's JSON schema) and effort `high`. Opus 5.5 defaults to `medium`, and writing a precise
      spec is intelligence-sensitive. Effort is omitted for models that reject it.
      `temperature`/`top_p` are never sent, because current models reject them.
    - **Server-side refusal fallback.** `fallbacks="default"` with beta
      `server-side-fallback-2026-07-01` is sent only for Claude Fable/Mythos 5.x, Opus 5/5.5 and
      Sonnet 5.5 (`SERVER_SIDE_FALLBACK_PREFIXES`). These are the models whose documentation says
      to opt in. Claude Haiku 5.5 documents that the parameter must not be sent, and for older
      models it is undocumented. On those models a refusal is simply an invalid sample.
    - **OpenAI.** OpenAI requests use strict JSON-schema output and `store=False`.
    - **Bad samples.** A refusal, a truncation or unparsable output becomes an invalid
      `GeneratedSpec` (`error` set) and is rejected with `GENERATION_ERROR`. API errors become
      `LLMUnavailableError`, which exits 2.
    - **Size limits.** Each candidate's repeated clauses are merged (`distinct_clauses`). A
      candidate that still has more than 32 clauses or 8000 characters is rejected with
      `UNSUPPORTED_SPEC`, so one runaway sample cannot stall `disambiguate` or `bench --model`.
    - **Determinism.** LLM sampling is *not* deterministic. Everything after generation is
      deterministic for a given set of candidates: Engine 1 filtering, Engine 3 clustering and
      reward scoring.
11. **SDK floors.** The `[llm]` extra requires `anthropic>=2.20.0` and `openai>=3.66.0`, the
    versions the tests ran against. SPECS lists `anthropic>=0.40.0` and `openai>=1.50.0`, but
    those versions lack `output_config`, `fallbacks` and `stop_details`. With them the generator
    would fail with a `TypeError` instead of a clear message. A lower floor would need a test run
    on that version, which has not been done.
12. **The GitHub workflow example** (`.github/workflows/specaudit-example.yml`).
    - It uses the current action versions, checked against their release pages on 2026-12-12:
      `actions/checkout@v7` and `github/codeql-action/upload-sarif@v4`.
    - `astral-sh/setup-uv` is pinned to the release tag `v10.4.2`: it publishes no floating
      major tag (`v10` did not resolve, `v10.4.2` did).
    - Its comments no longer tell users to `pip install specaudit`, since the package is not on
      PyPI.
    - The workflow has not been run on GitHub.

## Alternatives
- **Exit 1 for load errors and crashes**, as one "not passed" code. Rejected: CI cannot then tell
  a broken run from a failing gate.
- **Exact big ints in JSON** (Python's `json` can write them once the digit limit is raised).
  Rejected: the limit is process-global, it protects against quadratic-time conversion, and
  Python's own `json.loads` could not read the result back under the default limit.
- **Keeping a guessed `informationUri`.** Rejected: a URL that may not exist, presented as the
  project's home page, is a placeholder presented as real.
- **Always sending `fallbacks="default"`.** Rejected: the parameter is documented only for some
  models, and for Haiku 5.5 its documentation says not to send it.
- **Letting `--max-mutants 0` through.** Rejected for the CLI (see 7). Kept in the library for
  callers that want Engines 1 and 4 only.

## Consequences
- CI can rely on 0/1/2. A user sees why a gate failed in the terminal, JSON and SARIF outputs.
- JSON consumers must accept a string where an extremely large integer would be.
- SARIF consumers that require `informationUri` (it is optional) will not get one until the
  project declares a home page in `pyproject.toml` (`[project.urls] Homepage = …`).
- The LLM paths are tested only with fakes behind the provider protocol (CLAUDE.md rule 3) and
  with the real SDKs serialising requests to a local fake transport. They have not been run
  against the live Anthropic or OpenAI APIs.
