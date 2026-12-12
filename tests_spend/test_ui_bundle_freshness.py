"""Freshness, manifest integrity, and syntax checks for ``spend_app/ui/`` partials."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

import spend_app.ui as ui_pkg
from spend_app.ui.build import (
    CSS_PARTS,
    DEFAULT_TARGET,
    HTML_PARTS,
    JS_PARTS,
    MANIFEST,
    UI_DIR,
    assemble_wealthfront_ui,
    check_wealthfront_ui,
    validate_manifest,
    write_wealthfront_ui,
)
from spend_app.ui.build import (
    main as build_main,
)

ROOT = Path(__file__).resolve().parents[1]


def _copy_partials(dest: Path) -> Path:
    for subdir in MANIFEST:
        shutil.copytree(UI_DIR / subdir, dest / subdir)
    return dest


def test_assembled_ui_matches_checked_in_bundle_byte_for_byte():
    assembled = assemble_wealthfront_ui()
    raw_bytes = DEFAULT_TARGET.read_bytes()
    with DEFAULT_TARGET.open("r", encoding="utf-8", newline="") as fh:
        raw_text = fh.read()

    assert "\r" not in assembled, "assembled UI must preserve LF line endings"
    assert assembled == raw_text, (
        "spend_app/wealthfront_ui.html is out of sync with spend_app/ui/ partials; "
        "run `python -m spend_app.ui.build` to regenerate it"
    )
    assert assembled.encode("utf-8") == raw_bytes


def test_manifest_accounts_for_all_partials_with_clean_lf_hygiene():
    validate_manifest()
    assert set(MANIFEST) == {"css", "html", "js"}
    assert len(CSS_PARTS) == 10
    assert "75_report_controls.css" in CSS_PARTS
    assert len(HTML_PARTS) == 6
    assert len(JS_PARTS) == 13
    assert "25_report_controls.js" in JS_PARTS

    for subdir, expected in MANIFEST.items():
        folder = UI_DIR / subdir
        entries = list(folder.iterdir())
        assert not [entry for entry in entries if entry.is_dir()], (
            f"unexpected subdirectories in {folder}"
        )
        actual_names = sorted(entry.name for entry in entries if entry.is_file())
        assert sorted(expected) == actual_names
        assert len(set(expected)) == len(expected)

        for name in expected:
            partial = folder / name
            with partial.open("r", encoding="utf-8", newline="") as fh:
                text = fh.read()
            assert "\r" not in text, f"CRLF found in {partial}"
            assert text and not text.startswith("\n"), (
                f"leading blank line in {partial}"
            )
            assert text.endswith("\n") and not text.endswith("\n\n"), (
                f"partial must end with exactly one LF: {partial}"
            )


def test_manifest_validation_rejects_orphan_and_missing_partials(tmp_path):
    orphan_root = _copy_partials(tmp_path / "with_orphan")
    (orphan_root / "js" / "99_rogue.js").write_text("console.log('rogue');\n", encoding="utf-8")

    with pytest.raises(ValueError, match="99_rogue.js"):
        validate_manifest(orphan_root)
    with pytest.raises(ValueError, match="99_rogue.js"):
        assemble_wealthfront_ui(orphan_root)

    missing_root = _copy_partials(tmp_path / "with_missing")
    (missing_root / "css" / CSS_PARTS[-1]).unlink()

    with pytest.raises(FileNotFoundError, match=CSS_PARTS[-1]):
        validate_manifest(missing_root)
    with pytest.raises(FileNotFoundError, match=CSS_PARTS[-1]):
        assemble_wealthfront_ui(missing_root)


def test_cli_check_passes_for_checked_in_bundle_without_warnings():
    result = subprocess.run(
        [sys.executable, "-W", "error", "-m", "spend_app.ui.build", "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert "OK:" in result.stdout


def test_cli_check_reports_stale_and_write_is_idempotent(tmp_path, capsys):
    target = tmp_path / "wealthfront_ui.html"
    target.write_text("<!doctype html>\n<html><body>stale</body></html>\n", encoding="utf-8")

    assert check_wealthfront_ui(target=target) is False
    assert build_main(["--check", "--target", str(target)]) == 1
    captured = capsys.readouterr()
    assert "STALE:" in captured.err

    assert write_wealthfront_ui(target=target) is True
    assert check_wealthfront_ui(target=target) is True
    assert target.read_bytes() == DEFAULT_TARGET.read_bytes()
    assert write_wealthfront_ui(target=target) is False
    assert build_main(["--check", "--target", str(target)]) == 0


def test_js_partials_and_assembled_scripts_parse_with_node(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is needed for JS syntax checks")

    for name in JS_PARTS:
        path = UI_DIR / "js" / name
        result = subprocess.run(
            [node, "--check", str(path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert result.returncode == 0, f"{name} failed node --check:\n{result.stderr}"

    assembled = assemble_wealthfront_ui()
    scripts = re.findall(r"<script>(.*?)</script>", assembled, re.DOTALL)
    assert len(scripts) == 2

    for idx, script in enumerate(scripts):
        script_path = tmp_path / f"assembled_{idx}.js"
        script_path.write_text(script, encoding="utf-8")
        result = subprocess.run(
            [node, "--check", str(script_path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert result.returncode == 0, (
            f"assembled script #{idx} failed node --check:\n{result.stderr}"
        )


def test_brand_sprite_partial_is_valid_svg_and_package_lazy_exports():
    svg_text = (UI_DIR / "html" / "10_brand_sprite.svg").read_text(encoding="utf-8")
    root = ET.fromstring(svg_text)
    assert root.tag == "{http://www.w3.org/2000/svg}svg"
    symbols = {
        el.attrib["id"]
        for el in root.findall("{http://www.w3.org/2000/svg}symbol")
        if "id" in el.attrib
    }
    assert {"claude", "codex", "openai", "opencode", "custom"} <= symbols

    assert ui_pkg.assemble_wealthfront_ui is assemble_wealthfront_ui
    assert ui_pkg.write_wealthfront_ui is write_wealthfront_ui
    assert ui_pkg.CSS_PARTS == CSS_PARTS
    assert ui_pkg.HTML_PARTS == HTML_PARTS
    assert ui_pkg.JS_PARTS == JS_PARTS


def test_gitattributes_enforces_lf_on_ui_bundle_and_partials():
    gitattributes = ROOT / ".gitattributes"
    assert gitattributes.is_file(), ".gitattributes must exist at repository root"

    rules: dict[str, set[str]] = {}
    for raw_line in gitattributes.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) >= 2:
            rules[parts[0]] = set(parts[1:])

    required_patterns = (
        "spend_app/*.html",
        "spend_app/ui/**/*.css",
        "spend_app/ui/**/*.html",
        "spend_app/ui/**/*.js",
        "spend_app/ui/**/*.svg",
    )
    for pattern in required_patterns:
        assert pattern in rules, f"missing .gitattributes LF rule for {pattern}"
        attrs = rules[pattern]
        assert "text" in attrs and "eol=lf" in attrs, (
            f".gitattributes rule for {pattern} must specify `text eol=lf`, got {attrs!r}"
        )

    all_targets = ["spend_app/wealthfront_ui.html"] + [
        f"spend_app/ui/{subdir}/{name}"
        for subdir, names in MANIFEST.items()
        for name in names
    ]
    git_exe = shutil.which("git")
    if git_exe and (ROOT / ".git").exists():
        result = subprocess.run(
            [git_exe, "check-attr", "eol", "--", *all_targets],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr or result.stdout
        lines = [ln.strip() for ln in result.stdout.splitlines() if ln.strip()]
        assert len(lines) == len(all_targets)
        for target, line in zip(all_targets, lines, strict=True):
            assert line.endswith(": eol: lf"), (
                f"git check-attr did not report eol=lf for {target}: {line}"
            )
