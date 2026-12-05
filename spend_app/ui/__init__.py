"""Modular source partials and deterministic bundler for ``spend_app/wealthfront_ui.html``.

Exports are resolved lazily via ``__getattr__`` so running
``python -m spend_app.ui.build`` does not pre-import the submodule and trigger
a ``runpy`` RuntimeWarning.
"""

from __future__ import annotations

__all__ = [
    "BODY_HTML_PARTS",
    "CSS_PARTS",
    "HEAD_PART",
    "HTML_PARTS",
    "JS_PARTS",
    "MANIFEST",
    "assemble_wealthfront_ui",
    "check_wealthfront_ui",
    "validate_manifest",
    "write_wealthfront_ui",
]


def __getattr__(name: str):
    if name in __all__:
        from spend_app.ui import build

        return getattr(build, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
