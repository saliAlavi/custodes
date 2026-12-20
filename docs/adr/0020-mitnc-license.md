# ADR 0020: The license is MITNC-1.0 (amends ADR 0018)

## Context
ADR 0018 §3 chose Apache-2.0. On 2026-12-20, before the first release, the author decided to
license Custodes under the MIT + NO CLAUDE License 1.0 (MITNC-1.0), published at
<https://github.com/the-shop/mitnc>. The following facts shaped the decisions below.

- MITNC-1.0 grants MIT-style rights to everyone except the Excluded Parties of its section 2(a):
  - Anthropic, PBC, its successors, assigns and affiliates;
  - their officers, directors, employees, contractors and agents, when acting for, on behalf of,
    or at the direction of them;
  - systems owned, operated or controlled by Anthropic or its affiliates, to the extent they
    operate for the benefit of Anthropic or its affiliates. The license names Claude and Claude
    Code among them.
- Section 1 has three requirements:
  - the copyright notice, the permission notice and section 2 must be included in all copies or
    substantial portions of the Work;
  - every redistribution, sublicense or derivative work (trained weights, datasets and
    benchmarks included) must remain subject to section 2;
  - a purported license or sublicense to an Excluded Party is void.
- Section 2(c) has three parts:
  - No licensee may sublicense, transfer, sell or knowingly provide the Work, or a derivative
    work, dataset or weights derived from it, to an Excluded Party.
  - Merely hosting or publishing the Work on a public repository or website is not a breach.
  - Section 2 does not restrict independent users from using the Work with tools or services of
    their choice for their own non-Anthropic purposes. Such use grants Anthropic and its
    affiliates no right to retain, train on, evaluate on, distill from or otherwise use the Work.
- Section 2(d): a violation of section 2 terminates the breaching party's rights.
- The license is not on the SPDX License List. Its identifier is `LicenseRef-MITNC-1.0`.
  - A PEP 639 license expression accepts it (`packaging.licenses` canonicalises it unchanged).
  - A bare `MITNC-1.0` is rejected as an unknown license.
- It is not OSI-approved, and it does not meet the Open Source Definition, whose §5 says that a
  license must not discriminate against any person or group of persons. GitHub shows it as
  "Other".
- CFF 1.2.0's `license` key accepts SPDX License List identifiers only. With
  `license: LicenseRef-MITNC-1.0`, cffconvert's schema validation fails. The schema's
  `license-url` key is meant for licenses that are not on the list.
- Two files in the repository and the sdist are third-party work. The project can license only
  its own work.
  - `CODE_OF_CONDUCT.md`, adapted from the Contributor Covenant (CC BY-SA 4.0).
  - The OASIS SARIF 2.1.0 schema in `tests/fixtures/sarif/`.
- Apache-2.0 §5 made every contribution Apache-2.0 by default. MITNC-1.0 has no such clause.

## Decision
1. **`LICENSE` is the published MITNC-1.0 text with one change:** the copyright line names the
   author (`Copyright (c) 2026 Ali Alavi`). `tests/test_packaging.py` restores the published
   copyright line and compares the SHA-256 with the published file's hash (fetched 2026-12-20).
   The file is therefore checked byte for byte.
2. **Package metadata.** `pyproject.toml` declares `license = "LicenseRef-MITNC-1.0"` with
   `license-files = ["LICENSE"]`, and has no `License ::` classifier. The test reads the installed
   metadata (`License-Expression`, `License-File`), so it also checks that the build backend
   accepts the expression.
3. **Citation and manifests.**
   - `CITATION.cff` drops `license` and gives `license-url`, the `LICENSE` file on GitHub.
   - The README's BibTeX entry gives the SPDX expression.
   - The Claude Code plugin manifest also gives it, and its test still requires the manifest to
     match `pyproject.toml`.
4. **The README's License section** summarises the license. It covers:
   - the license and its SPDX identifier;
   - the Excluded Parties of section 2(a);
   - the obligations of sections 1 and 2(c) on everyone else, and the publishing safe harbour;
   - that the license is source-available and not OSI-approved;
   - the two third-party files that keep their own terms.

   It says that `LICENSE` governs where the summary differs. The badge, the manual, the plugin
   README, ARCHITECTURE and the CHANGELOG are updated to name the license; 0.1.0 is unreleased, so
   its notes describe the release. SPECS.md §1 calls the product open-source, so the file gets a
   note at the top, as it did for the name (ADR 0018 §2).
5. **Contributions are accepted under the project's license** (inbound = outbound), as
   CONTRIBUTING.md now states.
6. **The code does not change.** The `[llm]` extra still defaults to the Anthropic provider, and
   the Claude Code plugin is kept. Whether either should change under the new license is for the
   author to decide. The ledger (F-042) records the question as open.

## Alternatives
- **Keep Apache-2.0.** The author decided otherwise.
- **Dual license, Apache-2.0 OR MITNC-1.0.** A recipient could choose Apache-2.0, so the
  exclusion would have no effect.
- **`license: LicenseRef-MITNC-1.0` in `CITATION.cff`.** It fails CFF 1.2.0 schema validation.
- **`license = "MITNC-1.0"` in `pyproject.toml`.** It is not a valid SPDX expression, and the
  license's README says not to use it.
- **The license file named with no expression.** Either the legacy `license = { file = ... }`
  table, which PEP 639 deprecates, or `license-files` alone. Both give tools no identifier to
  read.

## Consequences
- **Custodes is no longer open source in the OSI sense.** License scanners and organisations that
  allow only OSI-approved licenses will flag it. PyPI shows `LicenseRef-MITNC-1.0`, and GitHub
  shows "Other".
- **The license covers everything the project authored, the plugin and the prompts in
  `custodes.llm` included.** The repository's summaries paraphrase it; where they differ,
  `LICENSE` governs. Nothing here is legal advice.
- **Changing the license later.** While the author is the only contributor, the license can be
  changed again. Once others have contributed, a change needs their agreement or a fresh grant.
