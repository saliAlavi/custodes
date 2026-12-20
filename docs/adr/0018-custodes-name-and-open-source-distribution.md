# ADR 0018: The name Custodes and the open-source distribution (amends ADR 0015)

## Context
The project was built under the working name SpecAudit: the distribution, the import package and
the command were all `specaudit`. Before the first public release (2026-12-20) the maintainer
chose to publish it as an open-source package. Three facts shaped the decisions below.

- **The name `specaudit` was taken on PyPI** by an unrelated project, an electronics spec
  validator (version 0.1.1, May 2025). That package imports as `spec_checker` and installs no
  console script, so it would not have clashed with `import specaudit`. But
  `pip install specaudit` would have installed someone else's code. PyPI also rejects new names
  that normalise to an existing one, so `spec-audit` was not available either.
- **Nothing had been released.** No user depended on the old names, so a rename would never be
  cheaper.
- **The intended uses span several channels.** SPECS.md names a CLI, a GitHub Action, an MCP
  server for Claude Code and other agents, and a Python library with an RLVR reward. Only the
  library and the CLI could be installed; the Action existed only as an example workflow, and the
  MCP server had to be registered by hand.

## Decision
1. **Rename to Custodes**, from *quis custodiet ipsos custodes* ("who guards the guards"). The
   name matches the project's tagline, "the verifier for the verifier". One name is used
   everywhere:
   - the PyPI distribution, the import package and the console script are `custodes`;
   - the environment variables `SPECAUDIT_*` are `CUSTODES_*`;
   - the base exception `SpecAuditError` is `CustodesError`;
   - the SARIF fingerprint key and property bag, the SMT-LIB2 `:specaudit-*` attributes, the
     sandbox module name and the MCP server name are renamed in the same way;
   - the contract recogniser accepts imports from `custodes` only. The old name is not kept as
     an alias, because no released version used it.

   The GitHub repository moves to `github.com/saliAlavi/custodes`. The maintainer renames it,
   and GitHub redirects the old URL.
2. **Historical records keep the old name.** ADRs 0001 to 0017, the entries of
   `docs/IMPLEMENTATION_LOG.md` before F-037, and SPECS.md are records of what was specified and
   decided at the time, so they are not rewritten. Accepted ADRs are not edited at all, and this
   ADR is their name map: read `specaudit` as `custodes` and SpecAudit as Custodes. The ledger and
   SPECS.md each get a note at the top that says the same. All living documents use the new name:
   README, the manual, USAGE, ARCHITECTURE, CLAUDE.md and CHANGELOG (0.1.0 is unreleased, so its
   notes describe the release).
3. **Packaging.**
   - The license is Apache-2.0, declared as a PEP 639 license expression with `LICENSE`, the
     verbatim text from apache.org.
   - The version is declared once, as `custodes.__version__`. Hatchling reads it (`dynamic =
     ["version"]`).
   - The README is also dynamic. `hatch-fancy-pypi-readme` makes its relative links absolute
     (`https://github.com/saliAlavi/custodes/blob/main/...`) in the package metadata only, so
     they work on PyPI and stay relative on GitHub and in a checkout.
   - The sdist contains every file that `.gitignore` does not exclude, so the tests run from it.
4. **A reusable GitHub Action** (`action.yml`, a composite action) wraps the steps of the example
   workflow. It installs Custodes with `uv tool install`, from the action's own source by default
   so that the code matches the pinned ref, or from PyPI with the `version` input. It audits the
   `paths` input, writes SARIF, uploads it unless `upload-sarif` is `"false"`, and then fails if
   the gate failed.
   - It changes the caller's environment as little as setup-uv allows:
     - setup-uv runs with `UV_NO_MODIFY_PATH` set, so it puts neither its uv, nor the tool and
       Python directories, on the caller's `PATH`; the action calls uv through setup-uv's
       `uv-path` output;
     - `add-problem-matchers: false` and `enable-cache: false`;
     - no `python-version` input, which would export `UV_PYTHON` to the caller's later steps;
     - the installed executable reaches the audit step as a step output, not through
       `GITHUB_PATH`.

     What remains (read in setup-uv's source at the pinned commit): setup-uv exports
     `UV_PYTHON_INSTALL_DIR` for the rest of the job, and `uv tool install` writes Custodes
     under the runner's home directory.
   - The upload's code scanning category is the `category` input (default `custodes`). One job
     can upload a category only once, and an upload replaces the alerts of the previous upload
     with the same category, so each use of the action in a workflow needs its own.
   - Inputs reach its scripts only through `env`, so they cannot inject shell code.
5. **A Claude Code plugin** in the same repository: the marketplace `.claude-plugin/marketplace.json`
   lists the plugin `plugins/custodes`. The plugin has:
   - an `.mcp.json` that starts `uvx --from custodes==<version> custodes mcp`. The pin keeps the
     server and the skill on the same version, and uvx needs no prior installation;
   - the skill `audit-specs`, whose reference `findings.md` is copied from the manual's finding
     tables;
   - `network.hosts` declaring `pypi.org` and `files.pythonhosted.org`, the hosts uvx reaches.
     Custodes itself makes no network requests.

   A skill alone cannot replace the package. It is instructions, and the verdicts need Z3 and
   the sandbox, so the plugin is a thin layer over the package.
6. **CI and releases.**
   - `.github/workflows/ci.yml` runs ruff, the formatter check and mypy; the full suite on
     Python 3.11 to 3.15 (with the release gate of SPECS.md section 9, at least 85% coverage, on
     3.11); a build with `twine check --strict` and a smoke test of the installed wheel; and the
     action on the examples.
   - `.github/workflows/release.yml` runs on a `v*` tag. It checks that the tag, `__version__`
     and a dated CHANGELOG section agree and runs `tests/test_packaging.py`. It then builds,
     publishes to PyPI with trusted publishing (OIDC, no stored token, PEP 740 attestations by
     default) from the `pypi` environment, and creates the GitHub release from the CHANGELOG
     section.
   - Every action in the workflows and in `action.yml` is pinned to a commit SHA (resolved from
     the release tag with `git ls-remote` on 2026-12-20), with the release in a comment.
     Dependabot proposes updates to the actions and to `uv.lock`, after a 7-day cooldown.
7. **Consistency is tested.**
   - `tests/test_packaging.py` checks that the citation file, the plugin manifest, the MCP pin,
     the marketplace and the CHANGELOG agree with `custodes.__version__` and with the project
     metadata. The same holds for every pin and printed version (`custodes==`, `@v`,
     `Custodes 0.1.0`, the BibTeX version) in the README, the manual, the plugin's documents, the
     example workflow and the bug-report form. It also checks that the skill lists exactly the
     MCP server's tools and every finding kind.
   - `tests/test_github_action.py` runs the action's audit step for real on the examples.
   - `tests/test_cli_and_sarif.py` checks that `action.yml` and every workflow pin each action
     to one and the same commit, and that the manual's and the README's copies of the example
     workflow match the file.
   - `[tool.uv] cache-keys` includes `src/custodes/__init__.py`, so `uv run` rebuilds the
     editable install, and its version, after a version bump.
8. **Repository hygiene.**
   - `.claude/` (personal Claude Code skills and settings), `CLAUDE.local.md` and Slurm job logs
     (`logs/`, `slurm-*.out`) are ignored by git. They contain machine- and account-specific
     details that do not belong in a public repository.
   - Contributor-facing files are added: `CONTRIBUTING.md` (including the release steps),
     `SECURITY.md` (reporting, and the sandbox's limits as the threat model),
     `CODE_OF_CONDUCT.md` (Contributor Covenant 3.0), `CITATION.cff`, issue forms and a
     pull-request template.
9. **The `[llm]` install hint names PyPI** (amends ADR 0015 decision 8, its change to ADR 0013
   §10). ADR 0015 made `llm.generator.INSTALL_HINT` say `uv sync --extra llm` (or
   `pip install -e '.[llm]'`) in a checkout, because the package was not on PyPI. It now says
   `pip install 'custodes[llm]' (or uv tool install 'custodes[llm]'; in a Custodes checkout, uv
   sync --extra llm)`. The `disambiguate` help and the `custodes.llm` docstring say the same.

## Alternatives
- **Keep SpecAudit and publish as `specaudit-z3` (or `pyspecaudit`).** This was the smallest
  change. The install name would then differ from the import name and the command, and
  `pip install specaudit` would stay a trap for users. The maintainer chose the rename.
- **Ship only a Claude skill.** A skill is instructions plus small scripts. It cannot run Z3 or
  the sandbox itself, so it would still need the package. Rejected as the primary channel; the
  plugin is an addition to the package.
- **Absolute links in README.md.** This is simpler, but the links would point at `main` from
  every branch and fork, and would not work offline in a checkout. The build-time rewrite keeps
  both views correct.
- **A static version in `pyproject.toml` read back with `importlib.metadata`.** Running the
  package from a source tree without installing it would then fail to find the version.
  Rejected; `__version__` stays the single literal.
- **Floating action tags (`@v7`).** These are more readable, but a moved tag can change what a
  release workflow runs. Commit SHAs with Dependabot updates are GitHub's recommended hardening.

## Consequences
- Users install with `pip install custodes`, `uv tool install custodes` or `uvx custodes`, use
  `saliAlavi/custodes@v<version>` in workflows, and install the plugin from the marketplace
  `saliAlavi/custodes`.
- Each release changes the version in `CITATION.cff`, `plugin.json`, the `.mcp.json` pin, the
  CHANGELOG heading and the documents listed in decision 7, besides `__version__`.
  `tests/test_packaging.py` names any of these that still has the old version, and
  CONTRIBUTING.md lists them.
- Before the first `pip install custodes` works, the maintainer must push the repository, add
  the PyPI trusted publisher and the `pypi` environment, and push the tag `v0.1.0`. Until then,
  the PyPI badges, the plugin's `uvx` command and the action's `version` input have nothing to
  install.
- Neither the action nor the workflows have run on GitHub yet. The action's audit logic is
  tested locally. The workflows pass `actionlint` (with shellcheck) and schema validation, and
  `zizmor` reports two low-severity suggestions. It suggests a `$/` self-repository form for
  `uses: ./`, which is kept because `./` is the documented form.
- Dependabot updates the pins in the workflow files and `action.yml` only. Its pull requests for
  `actions/checkout`, `astral-sh/setup-uv` and `github/codeql-action` therefore fail
  `tests/test_cli_and_sarif.py` until the copies of the example workflow in docs/MANUAL.md
  (section 5.2) and README.md are updated in the same pull request.
- The rename changed the label that seeds the input sampler's pseudo-random source
  (`engines/sampling.py`, `_RANDOM_SOURCE_LABEL`, now `custodes-sampling-random-source`; see
  ADR 0014). With the same `random_seed`, dynamic checks now draw different inputs than the
  pre-rename tree did. Results remain deterministic for a given version and seed. One documented
  example changed: in manual section 9, 2 of the 50 cross-check samples of `third` violate the
  contract, where 1 did before. No release used the old label.
