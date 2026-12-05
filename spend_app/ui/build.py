"""Deterministic zero-dependency bundler for ``spend_app/wealthfront_ui.html``.

Run ``python -m spend_app.ui.build`` after editing any partial under
``spend_app/ui/{css,html,js}/``, or ``python -m spend_app.ui.build --check`` in
CI/tests to verify that the generated ``spend_app/wealthfront_ui.html`` matches
the modular sources byte-for-byte.
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path

UI_DIR = Path(__file__).resolve().parent
DEFAULT_TARGET = UI_DIR.parent / "wealthfront_ui.html"

HEAD_PART = "00_head.html"

CSS_PARTS: tuple[str, ...] = (
    "00_tokens.css",
    "10_layout_hero.css",
    "20_cards_drawers.css",
    "30_settings_onboarding.css",
    "40_h5_account.css",
    "50_h10_ops.css",
    "60_h9_analytics.css",
    "70_d2_pulse_overrides.css",
    "80_glass_motion.css",
)

BODY_HTML_PARTS: tuple[str, ...] = (
    "10_brand_sprite.svg",
    "20_shell_main.html",
    "30_h9_analytics.html",
    "40_h9_detail.html",
    "50_dock_diagnostics_overlays.html",
)

HTML_PARTS: tuple[str, ...] = (HEAD_PART, *BODY_HTML_PARTS)

JS_PARTS: tuple[str, ...] = (
    "00_brands_state.js",
    "10_hero_chart.js",
    "20_limits_cards.js",
    "30_onboarding.js",
    "40_drag_load.js",
    "50_settings_connections.js",
    "60_h5_cloud.js",
    "70_host_controls_select.js",
    "80_h11_settings.js",
    "85_controls_wiring.js",
    "90_h9_analytics.js",
    "95_h10_ops_boot.js",
)

MANIFEST: dict[str, tuple[str, ...]] = {
    "css": CSS_PARTS,
    "html": HTML_PARTS,
    "js": JS_PARTS,
}

# Explicit seam overrides that differ from a single blank line so every partial
# stays free of leading/trailing blank lines while assembling byte-identically
# to the monolithic ``spend_app/wealthfront_ui.html``.
_BODY_HTML_SEPARATORS: dict[tuple[str, str], str] = {
    ("20_shell_main.html", "30_h9_analytics.html"): "",
}
_JS_SEPARATORS: dict[tuple[str, str], str] = {
    ("60_h5_cloud.js", "70_host_controls_select.js"): "\n\n",
}


def _read_text_exact(path: Path) -> str:
    """Read UTF-8 text without newline translation so LF is preserved on all OSes."""
    with path.open("r", encoding="utf-8", newline="") as fh:
        return fh.read()


def _write_text_exact(path: Path, content: str) -> None:
    """Atomically write UTF-8 text with exact LF line endings preserved."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(content)
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def validate_manifest(ui_dir: Path | None = None) -> None:
    """Ensure every declared partial exists and no orphan files live in ``css/``, ``html/``, or ``js/``."""
    root = Path(ui_dir) if ui_dir is not None else UI_DIR
    for subdir, expected in MANIFEST.items():
        if len(set(expected)) != len(expected):
            raise ValueError(f"Duplicate entries in {subdir} manifest: {expected!r}")
        folder = root / subdir
        if not folder.is_dir():
            raise FileNotFoundError(f"Missing UI partials directory: {folder}")

        entries = list(folder.iterdir())
        unexpected_dirs = sorted(entry.name for entry in entries if entry.is_dir())
        if unexpected_dirs:
            raise ValueError(
                f"Unexpected subdirectories in {folder}: {', '.join(unexpected_dirs)}"
            )

        actual_files = {entry.name for entry in entries if entry.is_file()}
        expected_set = set(expected)

        missing = [name for name in expected if name not in actual_files]
        if missing:
            raise FileNotFoundError(
                f"Missing UI partials in {folder}: {', '.join(missing)}"
            )

        extra = sorted(actual_files - expected_set)
        if extra:
            raise ValueError(
                f"Unlisted UI partials in {folder} (add to manifest or remove): {', '.join(extra)}"
            )


def _join_parts(
    directory: Path,
    names: tuple[str, ...],
    *,
    separators: dict[tuple[str, str], str] | None = None,
    default_sep: str = "\n",
) -> str:
    sep_map = separators or {}
    chunks: list[str] = []
    for idx, name in enumerate(names):
        if idx > 0:
            chunks.append(sep_map.get((names[idx - 1], name), default_sep))
        chunks.append(_read_text_exact(directory / name))
    return "".join(chunks)


def assemble_wealthfront_ui(ui_dir: Path | None = None) -> str:
    """Assemble ``spend_app/wealthfront_ui.html`` deterministically from ``spend_app/ui/`` partials."""
    root = Path(ui_dir) if ui_dir is not None else UI_DIR
    validate_manifest(root)

    head_html = _read_text_exact(root / "html" / HEAD_PART)
    css_bundle = _join_parts(root / "css", CSS_PARTS)
    body_html = _join_parts(
        root / "html",
        BODY_HTML_PARTS,
        separators=_BODY_HTML_SEPARATORS,
    )
    js_bundle = _join_parts(
        root / "js",
        JS_PARTS,
        separators=_JS_SEPARATORS,
    )

    return (
        f"{head_html}"
        "<style>\n"
        f"{css_bundle}"
        "</style>\n"
        "</head>\n"
        "<body>\n"
        "\n"
        f"{body_html}"
        "\n"
        "<script>\n"
        f"{js_bundle}"
        "</script>\n"
        "</body>\n"
        "</html>\n"
    )


def check_wealthfront_ui(
    target: Path | None = None,
    *,
    ui_dir: Path | None = None,
) -> bool:
    """Return True if ``target`` exists and matches the assembled UI byte-for-byte."""
    dest = Path(target) if target is not None else DEFAULT_TARGET
    assembled = assemble_wealthfront_ui(ui_dir=ui_dir)
    if not dest.is_file():
        return False
    return _read_text_exact(dest) == assembled


def write_wealthfront_ui(
    target: Path | None = None,
    *,
    ui_dir: Path | None = None,
) -> bool:
    """Write the assembled UI to ``target`` if missing or stale. Returns True when written."""
    dest = Path(target) if target is not None else DEFAULT_TARGET
    assembled = assemble_wealthfront_ui(ui_dir=ui_dir)
    if dest.is_file() and _read_text_exact(dest) == assembled:
        return False
    _write_text_exact(dest, assembled)
    return True


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m spend_app.ui.build",
        description="Assemble spend_app/wealthfront_ui.html from spend_app/ui/ partials.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify the target bundle matches assembled partials without modifying files.",
    )
    parser.add_argument(
        "--target",
        type=Path,
        default=None,
        help="Override target HTML output path (defaults to spend_app/wealthfront_ui.html).",
    )
    parser.add_argument(
        "--ui-dir",
        type=Path,
        default=None,
        help="Override partials root directory (defaults to spend_app/ui).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    target = args.target if args.target is not None else DEFAULT_TARGET
    try:
        if args.check:
            if check_wealthfront_ui(target=target, ui_dir=args.ui_dir):
                print(f"OK: {target} is up to date.")
                return 0
            print(
                f"STALE: {target} does not match spend_app/ui/ partials. "
                "Run `python -m spend_app.ui.build` to regenerate it.",
                file=sys.stderr,
            )
            return 1

        updated = write_wealthfront_ui(target=target, ui_dir=args.ui_dir)
        status = "Updated" if updated else "Up to date"
        print(f"{status}: {target}")
        return 0
    except (FileNotFoundError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
