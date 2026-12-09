"""Usability check for the Markdown docs.

Every setup, upgrade and recovery procedure a user needs must still be written down, and no
relative link or heading anchor may be broken. A procedure is *present* when its heading and its
key commands appear in the named document.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".git", ".venv", "node_modules", "tests_spend", "build", "dist"}

# procedure -> {document: (headings that must exist, text that must appear)}
PROCEDURES: dict[str, dict[str, tuple[tuple[str, ...], tuple[str, ...]]]] = {
    "install": {
        "README.md": (
            ("Install",),
            ("install-native.ps1", "python -m pip install", "gh attestation verify"),
        ),
        "docs/native-app.md": (("Install and update",), ("x64-setup.exe",)),
    },
    "connect each provider": {
        "docs/providers.md": (
            (
                "Connecting sources",
                "Connecting documented provider APIs",
                "Supported sources matrix",
            ),
            (
                "Claude Code",
                "Codex",
                "OpenCode",
                "ZCode",
                "Grok Build",
                "Antigravity",
                "Muse",
                "Traycer",
                "OpenRouter",
                "DeepSeek",
                "OpenAI",
                "Anthropic",
                "Z.AI",
                "Settings → Sources",
            ),
        ),
    },
    "hub setup and pairing": {
        "docs/self-hosting.md": (
            (
                "Docker (tailnet-only, recommended)",
                "First-run setup right after deploy",
                "Without Docker (Caddy on the tailnet)",
            ),
            ("Connect other computers", "burnrate hub create-owner"),
        ),
        "docs/cloud-deployment.md": (("2. Configure & Launch",), ("deploy/cloud",)),
        "docs/configuration.md": (
            ("Command line",),
            ("burnrate sync", "burnrate machines"),
        ),
    },
    "update": {
        "README.md": (
            ("Upgrade, uninstall & build from source",),
            ("Install & restart",),
        ),
        "docs/native-app.md": (
            ("Install and update",),
            ("Check for updates", "Install & restart"),
        ),
        "docs/releasing.md": (("Steps",), ()),
    },
    "backup and restore": {
        "docs/troubleshooting.md": (("Backup and restore",), ("Restore",)),
        "docs/self-hosting.md": (("Back up the running hub",), ()),
        "docs/cloud-deployment.md": (
            ("3. Continuous Backups & Per-User Snapshots",),
            ("python -m spend_app.cloud.backup",),
        ),
    },
    "wipe": {
        "docs/privacy.md": (
            ("How to wipe",),
            ("burnrate wipe --credentials --data --yes",),
        ),
        "README.md": ((), ("burnrate wipe --credentials --data --yes",)),
    },
    "troubleshooting recovery": {
        "docs/troubleshooting.md": (
            (
                "Diagnosing stale or missing data",
                "Status legend",
                "Common situations",
                "Empty HUD right after install",
                "Port `17331` already in use",
                "Python version or pricing YAML load failure",
                "Advanced backfill (CLI-only)",
                "Backup and restore",
            ),
            (
                "burnrate doctor",
                "codex-local",
                "claude-local",
                "traycer-local",
                "opencode-local",
                "openai-admin",
                "anthropic-admin",
            ),
        ),
    },
    "code-signing verification": {
        "docs/code-signing.md": (
            ("What is signed", "What a signed app accepts as an update"),
            ("minisign",),
        ),
        "README.md": ((), ("gh attestation verify", "sha256sum -c")),
    },
    "security reporting": {
        "SECURITY.md": (
            (
                "Supported versions",
                "Reporting a vulnerability",
                "If a secret is exposed",
            ),
            ("security/advisories/new",),
        ),
        "CODE_OF_CONDUCT.md": (("Reporting",), ("security/advisories/new",)),
    },
    "contributing": {
        "CONTRIBUTING.md": (
            (
                "Development setup",
                "Checks to run",
                "Adding a provider",
                "Adding a price revision",
            ),
            ("python -m pytest", "spend_app.ui.build", "uv export"),
        ),
    },
}


def _markdown_files() -> list[Path]:
    return sorted(
        path
        for path in ROOT.rglob("*.md")
        if not SKIP_DIRS.intersection(path.relative_to(ROOT).parts)
    )


def _outside_code(text: str) -> str:
    """Return ``text`` with fenced code blocks removed."""
    return re.sub(r"^(```|~~~).*?^\1[^\n]*$", "", text, flags=re.DOTALL | re.MULTILINE)


def _headings(path: Path) -> list[str]:
    text = _outside_code(path.read_text(encoding="utf-8"))
    return [
        m.group(1).strip()
        for m in re.finditer(r"^#{1,6}\s+(.+?)\s*#*\s*$", text, flags=re.MULTILINE)
    ]


def _slug(heading: str) -> str:
    """GitHub's heading anchor: lowercase, drop punctuation, spaces to hyphens."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading).replace("`", "").lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def _anchors(path: Path) -> set[str]:
    seen: dict[str, int] = {}
    anchors = set()
    for heading in _headings(path):
        slug = _slug(heading)
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        anchors.add(slug if count == 0 else f"{slug}-{count}")
    return anchors


@pytest.mark.parametrize("procedure", sorted(PROCEDURES))
def test_procedure_is_still_documented(procedure: str) -> None:
    for relative, (headings, needles) in PROCEDURES[procedure].items():
        path = ROOT / relative
        assert path.is_file(), f"{procedure}: {relative} is missing"
        text = path.read_text(encoding="utf-8")
        present = _headings(path)
        for heading in headings:
            assert heading in present, (
                f"{procedure}: {relative} lost the heading {heading!r}"
            )
        for needle in needles:
            assert needle in text, (
                f"{procedure}: {relative} no longer mentions {needle!r}"
            )


def test_no_broken_relative_links() -> None:
    link = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
    broken: list[str] = []
    for source in _markdown_files():
        text = _outside_code(source.read_text(encoding="utf-8"))
        text = re.sub(r"`[^`\n]*`", "", text)
        for target in link.findall(text):
            if re.match(r"[a-z][a-z0-9+.-]*:", target, flags=re.IGNORECASE):
                continue
            path_part, _, fragment = target.partition("#")
            destination = (
                source if not path_part else (source.parent / path_part).resolve()
            )
            where = f"{source.relative_to(ROOT)} -> {target}"
            if not destination.exists():
                broken.append(f"{where} (missing file)")
            elif (
                fragment
                and destination.suffix == ".md"
                and fragment.lower() not in _anchors(destination)
            ):
                broken.append(f"{where} (missing heading)")
    assert not broken, "\n".join(broken)


def test_no_broken_image_references() -> None:
    image = re.compile(r"<img[^>]+src=\"([^\"]+)\"|!\[[^\]]*\]\(([^)\s]+)\)")
    missing: list[str] = []
    for source in _markdown_files():
        for html_src, md_src in image.findall(source.read_text(encoding="utf-8")):
            target = html_src or md_src
            if re.match(r"[a-z][a-z0-9+.-]*:", target, flags=re.IGNORECASE):
                continue
            if not (source.parent / target).resolve().exists():
                missing.append(f"{source.relative_to(ROOT)} -> {target}")
    assert not missing, "\n".join(missing)
