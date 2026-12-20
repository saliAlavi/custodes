"""The release metadata agree with each other (ADR 0018).

The package version is declared once, in ``custodes.__version__``; the build reads it
from there.  Every other place that names a version or the project's identity (the
citation file, the Claude Code plugin and its marketplace, the CHANGELOG) must agree,
so a release cannot ship half-bumped.  The release workflow runs this file before it
builds.
"""

from __future__ import annotations

import json
import re
import tomllib
from importlib import metadata
from pathlib import Path
from typing import Any

import yaml

import custodes
from custodes.reporting.models import FindingKind

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = REPO_ROOT / "plugins" / "custodes"
SKILL_DIR = PLUGIN_ROOT / "skills" / "audit-specs"
REPOSITORY_URL = "https://github.com/saliAlavi/custodes"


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
    assert project["license"] == "Apache-2.0"
    assert project["license-files"] == ["LICENSE"]
    assert project["urls"]["Homepage"] == REPOSITORY_URL
    assert project["urls"]["Repository"] == REPOSITORY_URL


def test_the_license_file_is_the_apache_2_license() -> None:
    text = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "Apache License\n                           Version 2.0, January 2004" in text
    assert "END OF TERMS AND CONDITIONS" in text


def test_the_citation_file_matches_the_package() -> None:
    citation = yaml.safe_load((REPO_ROOT / "CITATION.cff").read_text(encoding="utf-8"))
    project = _pyproject()["project"]
    assert citation["cff-version"] == "1.2.0"
    assert citation["version"] == custodes.__version__
    assert citation["license"] == project["license"]
    assert citation["repository-code"] == REPOSITORY_URL
    (author,) = citation["authors"]
    (declared,) = project["authors"]
    assert f"{author['given-names']} {author['family-names']}" == declared["name"]
    assert author["email"] == declared["email"]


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


def test_the_skill_is_named_after_its_directory_and_fits_the_listing() -> None:
    frontmatter = _frontmatter(SKILL_DIR / "SKILL.md")
    assert frontmatter["name"] == SKILL_DIR.name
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
