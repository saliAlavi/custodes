"""The release metadata agree with each other (ADR 0018).

The package version is declared once, in ``custodes.__version__``; the build reads it
from there.  Every other place that names a version or the project's identity (the
citation file, the Claude Code plugin and its marketplace, the CHANGELOG) must agree,
so a release cannot ship half-bumped.  The release workflow runs this file before it
builds.
"""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from importlib import metadata
from pathlib import Path
from typing import Any

import pytest
import yaml

import custodes
from custodes.reporting.models import FindingKind

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = REPO_ROOT / "plugins" / "custodes"
SKILL_DIR = PLUGIN_ROOT / "skills" / "audit-specs"
SKILL_DIRS = sorted(path for path in (PLUGIN_ROOT / "skills").iterdir() if path.is_dir())
REPOSITORY_URL = "https://github.com/saliAlavi/custodes"
LICENSE_EXPRESSION = "Apache-2.0"
"""The SPDX identifier of the Apache License 2.0 (ADR 0023)."""

APACHE_LICENSE_SHA256 = "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"
"""SHA-256 of https://www.apache.org/licenses/LICENSE-2.0.txt, the verbatim text with the
appendix left as written. python-multipart and sniffio, two installed dependencies, ship a
license file with this hash (ADR 0023)."""

NOTICE = "Custodes\nCopyright 2026 {holder}\n"
"""The NOTICE file of section 4(d), which holds the copyright notice that redistributions keep."""

LICENSED_DOCUMENTS = (
    "README.md",
    "CONTRIBUTING.md",
    "CHANGELOG.md",
    "SPECS.md",
    "CITATION.cff",
    "pyproject.toml",
    "docs/MANUAL.md",
    "docs/AI_AGENTS.md",
    "docs/REFERENCE.md",
    "docs/USAGE.md",
    "docs/ARCHITECTURE.md",
    "plugins/custodes/README.md",
    "plugins/custodes/.claude-plugin/plugin.json",
)
"""Living documents that could name the license. The ADRs and the ledger are history: ADR 0020
and F-042 record the earlier MITNC-1.0 license, and ADR 0023 the MIT License that was chosen and
replaced before it was committed."""


def _pyproject() -> dict[str, Any]:
    return tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _frontmatter(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    match = re.match(r"---\n(.*?)\n---\n", text, re.DOTALL)
    assert match, f"{path} has no YAML frontmatter"
    data = yaml.safe_load(match.group(1))
    assert isinstance(data, dict)
    return data


def test_the_version_is_declared_once_and_the_build_reads_it() -> None:
    pyproject = _pyproject()
    assert "version" not in pyproject["project"]
    # The README is dynamic too: its relative links are made absolute for PyPI.
    assert sorted(pyproject["project"]["dynamic"]) == ["readme", "version"]
    assert pyproject["tool"]["hatch"]["version"]["path"] == "src/custodes/__init__.py"
    assert re.fullmatch(r"\d+\.\d+\.\d+", custodes.__version__)
    assert metadata.version("custodes") == custodes.__version__


def test_the_distribution_is_named_after_the_import_package_and_the_command() -> None:
    project = _pyproject()["project"]
    assert project["name"] == "custodes"
    assert project["scripts"] == {"custodes": "custodes.cli:main"}
    assert project["license"] == LICENSE_EXPRESSION
    assert project["license-files"] == ["LICENSE", "NOTICE"]
    assert project["urls"]["Homepage"] == REPOSITORY_URL
    assert project["urls"]["Repository"] == REPOSITORY_URL


def test_the_license_file_is_the_apache_license_2_0_verbatim() -> None:
    text = (REPO_ROOT / "LICENSE").read_bytes()
    assert text.startswith(b"\n                                 Apache License\n")
    assert hashlib.sha256(text).hexdigest() == APACHE_LICENSE_SHA256


def test_the_notice_file_names_the_author_as_copyright_holder() -> None:
    (author,) = _pyproject()["project"]["authors"]
    expected = NOTICE.format(holder=author["name"])
    assert (REPO_ROOT / "NOTICE").read_bytes() == expected.encode("utf-8")


def test_no_living_document_names_an_earlier_license() -> None:
    stale = [
        f"{name}:{text.count(chr(10), 0, match.start()) + 1}: {match.group(0)}"
        for name in LICENSED_DOCUMENTS
        for text in [(REPO_ROOT / name).read_text(encoding="utf-8")]
        for match in re.finditer(r"MITNC|LicenseRef-|NO CLAUDE|source-available|\bMIT\b", text)
    ]
    assert stale == []


def test_the_installed_metadata_declares_the_license() -> None:
    """The build backend accepts the SPDX expression and ships the text (PEP 639)."""
    declared = metadata.metadata("custodes")
    assert declared["License-Expression"] == LICENSE_EXPRESSION
    assert declared.get_all("License-File") == ["LICENSE", "NOTICE"]
    for name in ("LICENSE", "NOTICE"):
        shipped = metadata.distribution("custodes").read_text(f"licenses/{name}")
        assert shipped == (REPO_ROOT / name).read_text(encoding="utf-8"), name
    classifiers = declared.get_all("Classifier") or []
    assert [c for c in classifiers if c.startswith("License ::")] == []


def test_the_citation_file_matches_the_package() -> None:
    citation = yaml.safe_load((REPO_ROOT / "CITATION.cff").read_text(encoding="utf-8"))
    project = _pyproject()["project"]
    assert citation["cff-version"] == "1.2.0"
    assert citation["version"] == custodes.__version__
    # CFF 1.2.0's `license` takes SPDX License List identifiers, and Apache-2.0 is one.
    assert citation["license"] == LICENSE_EXPRESSION
    assert "license-url" not in citation
    assert citation["repository-code"] == REPOSITORY_URL
    (author,) = citation["authors"]
    (declared,) = project["authors"]
    assert f"{author['given-names']} {author['family-names']}" == declared["name"]
    assert author["email"] == declared["email"]


def test_the_readme_states_the_license_and_the_files_it_does_not_cover() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert re.search(r"\bMIT\b", readme) is None
    assert "badge/license-Apache--2.0-" in readme
    assert f"license = {{{LICENSE_EXPRESSION}}}," in readme  # the BibTeX entry
    section = readme.split("\n## License\n", 1)[1].split("\n## ", 1)[0]
    assert "[Apache License 2.0](LICENSE)" in section
    assert "[`NOTICE`](NOTICE)" in section
    assert "`CODE_OF_CONDUCT.md`" in section
    assert "`tests/fixtures/sarif/`" in section


def test_the_changelog_has_a_section_for_the_version() -> None:
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert re.search(rf"^## \[{re.escape(custodes.__version__)}\] - ", changelog, re.MULTILINE)


def test_the_marketplace_lists_the_plugin_in_this_repository() -> None:
    marketplace = _json(REPO_ROOT / ".claude-plugin" / "marketplace.json")
    assert marketplace["name"] == "custodes"
    (entry,) = marketplace["plugins"]
    assert entry["name"] == "custodes"
    assert entry["source"] == "./plugins/custodes"
    assert (REPO_ROOT / entry["source"]).resolve() == PLUGIN_ROOT
    assert "version" not in entry  # plugin.json is the one place that declares it


def test_the_plugin_and_its_mcp_server_pin_the_package_version() -> None:
    manifest = _json(PLUGIN_ROOT / ".claude-plugin" / "plugin.json")
    assert manifest["name"] == "custodes"
    assert manifest["version"] == custodes.__version__
    assert manifest["license"] == _pyproject()["project"]["license"]
    assert manifest["repository"] == REPOSITORY_URL
    servers = _json(PLUGIN_ROOT / ".mcp.json")["mcpServers"]
    assert servers == {
        "custodes": {
            "command": "uvx",
            "args": ["--from", f"custodes=={custodes.__version__}", "custodes", "mcp"],
        }
    }


VERSIONED_DOCUMENTS = (
    "README.md",
    "docs/MANUAL.md",
    "docs/AI_AGENTS.md",
    "docs/examples/ci/custodes.yml",
    "docs/REFERENCE.md",
    "docs/USAGE.md",
    "docs/ARCHITECTURE.md",
    "plugins/custodes/README.md",
    "plugins/custodes/skills/audit-specs/SKILL.md",
    "plugins/custodes/skills/audit-specs/findings.md",
    ".github/workflows/custodes-example.yml",
    ".github/ISSUE_TEMPLATE/bug_report.yml",
)
"""Living documents that name the current version. CONTRIBUTING.md names a future one in
its release example; CHANGELOG.md, the ADRs and the ledger are history."""

VERSION_MENTION = re.compile(
    r"(?:custodes==|custodes@v|[Cc]ustodes |version = \{|\"version\": \")"
    r"(\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?(?:\.post\d+)?(?:\.dev\d+)?)"
)
"""A pin (``custodes==``, ``@v``), a printed version (``Custodes 0.1.0``, ``custodes 0.1.0``,
``"version": "0.1.0"``) or the BibTeX ``version = {...}``."""


def test_every_document_names_the_current_version() -> None:
    """A release changes the version everywhere (CONTRIBUTING.md, "Releasing")."""
    stale = [
        f"{name}:{text.count(chr(10), 0, match.start()) + 1}: {match.group(0)}"
        for name in VERSIONED_DOCUMENTS
        for text in [(REPO_ROOT / name).read_text(encoding="utf-8")]
        for match in VERSION_MENTION.finditer(text)
        if match.group(1) != custodes.__version__
    ]
    assert stale == []


def test_the_skill_runs_the_cli_at_the_plugins_version() -> None:
    """Without a pin, uvx would run whatever release is newest, not the one the skill describes."""
    for path in PLUGIN_ROOT.rglob("*.md"):
        text = path.read_text(encoding="utf-8")
        assert re.findall(r"uvx --from custodes(?!==)", text) == [], path
    assert f"uvx --from custodes=={custodes.__version__} custodes audit" in (
        SKILL_DIR / "SKILL.md"
    ).read_text(encoding="utf-8")


def test_the_plugin_has_a_skill_for_specs_and_one_for_tests() -> None:
    assert [path.name for path in SKILL_DIRS] == ["audit-specs", "audit-tests"]
    tests_skill = (PLUGIN_ROOT / "skills" / "audit-tests" / "SKILL.md").read_text("utf-8")
    assert "`audit_tests` (`mcp__plugin_custodes_custodes__audit_tests`)" in tests_skill


@pytest.mark.parametrize("skill_dir", SKILL_DIRS, ids=lambda path: path.name)
def test_the_skill_is_named_after_its_directory_and_fits_the_listing(skill_dir: Path) -> None:
    frontmatter = _frontmatter(skill_dir / "SKILL.md")
    assert frontmatter["name"] == skill_dir.name
    description = frontmatter["description"]
    assert isinstance(description, str)
    # The Agent Skills limit; Claude Code's listing truncates at 1,536 characters.
    assert 0 < len(description) <= 1024
    assert "<" not in description  # no XML tags
    assert ">" not in description


def test_the_skill_names_every_tool_the_mcp_server_serves() -> None:
    from custodes.mcp_server import TOOL_NAMES  # the names the tests serve over stdio

    skill = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    table = set(re.findall(r"^\| `([a-z_]+)` \|", skill, re.MULTILINE))
    assert table == set(TOOL_NAMES)
    assert "mcp__plugin_custodes_custodes__" in skill  # plugin `custodes`, server `custodes`


def test_the_skill_reference_lists_every_finding_kind() -> None:
    reference = (SKILL_DIR / "findings.md").read_text(encoding="utf-8")
    section = reference.split("\n## Every finding kind\n", 1)[1].split("\n## ", 1)[0]
    listed = set(re.findall(r"^\| `([A-Z_]+)` \|", section, re.MULTILINE))
    assert listed == {kind.value for kind in FindingKind}
