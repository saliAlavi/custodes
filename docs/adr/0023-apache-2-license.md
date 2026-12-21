# ADR 0023: The license is Apache-2.0 again (supersedes ADR 0020)

## Context
ADR 0018 §3 chose Apache-2.0, and ADR 0020 replaced it with the MIT + NO CLAUDE License 1.0
(MITNC-1.0). On 2026-12-20, before the first release, the author decided to return to the Apache
License 2.0. Earlier that day they had chosen the MIT License; that change was never committed,
and this record was rewritten for Apache-2.0 before its first commit. The following facts shaped
the decisions below.

- The author is the only contributor: every commit in the history is theirs. No one else has
  to agree to the change.
- No version has been released. 0.1.0 is not on PyPI, and the repository has no tags.
  - The `LICENSE` file of commit d9922a0 is Apache-2.0.
  - From commit d253c05 to commit 94ebdec it is MITNC-1.0.
- Apache-2.0 is on the SPDX License List as `Apache-2.0` and is OSI-approved. Therefore:
  - the PEP 639 expression is the plain identifier `Apache-2.0`;
  - CFF 1.2.0's `license` key accepts it, so `CITATION.cff` needs no `license-url`;
  - GitHub's license detection names it.
- The verbatim text from apache.org has no copyright line. Its appendix only shows how to write
  a notice, with `[yyyy]` and `[name of copyright owner]` left as placeholders.
- ADR 0020 §6 and ledger entry F-042 left a question open. Do the `[llm]` extra's Anthropic
  default and the Claude Code plugin fit MITNC-1.0's section 2(c)? Apache-2.0 excludes no one,
  so the question no longer applies.

## Decision
1. **`LICENSE` is the verbatim text of https://www.apache.org/licenses/LICENSE-2.0.txt**, with
   the appendix as written, as in ADR 0018 §3 and commit d9922a0.
   - `tests/test_packaging.py` checks its SHA-256,
     `cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30`. python-multipart and
     sniffio, two of the installed dependencies, ship a license file with the same hash, as do
     id, mujoco and the SchemaStore schemas that check-jsonschema vendors.
2. **A `NOTICE` file holds the copyright notice**: `Custodes`, then `Copyright 2026 Ali Alavi`.
   Section 4(d) requires anyone who redistributes the work, also in binary form, to pass the
   attribution notices of `NOTICE` on. A copyright line inside `LICENSE` would only be covered by
   section 4(c), which speaks of the source form. `NOTICE` holds nothing else, as the Apache
   Software Foundation advises.
3. **Package metadata.** `pyproject.toml` declares `license = "Apache-2.0"` with
   `license-files = ["LICENSE", "NOTICE"]`, so the wheel ships both under
   `dist-info/licenses/`. It still has no `License ::` classifier, because PEP 639 deprecates
   those next to a license expression. `NOTICE` joins uv's cache keys, next to `LICENSE`.
4. **Citation and manifests.**
   - `CITATION.cff` gives `license: Apache-2.0`.
   - The README's BibTeX entry gives `license = {Apache-2.0}`.
   - The plugin manifest gives `Apache-2.0`, and its test still requires it to match
     `pyproject.toml`.
5. **Documents.**
   - The README's License section states the license in plain words: the permissions, the
     conditions (the license, `NOTICE`, copyright notices, marked changes), the patent grant and
     its end, no trademark rights and no warranty. It still names the two third-party files that
     keep their own terms: `CODE_OF_CONDUCT.md` and the vendored SARIF schema.
   - The badge, CONTRIBUTING, the plugin README, ARCHITECTURE, REFERENCE and the CHANGELOG name
     Apache-2.0. CONTRIBUTING keeps inbound = outbound, which the license's section 5 also
     states.
   - 0.1.0 is unreleased, so its CHANGELOG notes describe the release and do not mention
     MITNC-1.0.
   - SPECS.md's license note says that the "open-source" of §1 holds.
6. **A test keeps earlier licenses out of the living documents.** No living document may
   contain `MITNC`, `LicenseRef-`, `NO CLAUDE`, `source-available` or the word `MIT`. ADR 0020
   and ledger entry F-042 are history and keep their text.
7. **The code does not change.**

## Alternatives
- **Keep MITNC-1.0.** The author decided otherwise.
- **The MIT License.** Chosen first on the same day and replaced before it was committed. It is
  shorter, but it has no explicit patent grant and no contribution clause.
- **Fill in the appendix of `LICENSE`** with the year and the author, as GitHub's license picker
  does. That puts the copyright line where only section 4(c) covers it, and the file then no
  longer matches apache.org's text, so it can't be checked by the published hash.
- **No `NOTICE` file, as in ADR 0018.** Then no file that redistributions must keep names the
  author.
- **Keep the whole text in the test, as the MIT draft did.** The Apache text is 202 lines and
  published in one place, so its hash is the clearer check.

## Consequences
- **Custodes is open source in the OSI sense.** Organisations and license scanners that allow
  only OSI-approved licenses accept it. Once the change is published, PyPI shows `Apache-2.0` and
  GitHub shows "Apache License 2.0".
- **Users get an explicit patent license** from each contributor (section 3), which ends for a
  user who sues claiming that the work infringes a patent.
- **Redistributors carry `NOTICE`**, mark the files they change, and keep the copyright
  notices (section 4).
- **Changing the license again.** While the author is the only contributor, the license can be
  changed again. Once others have contributed, a change needs their agreement.
- Nothing here is legal advice.
