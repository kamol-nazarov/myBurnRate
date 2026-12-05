"""Theme, HTML loading, embedded fonts, and Windows 11 chrome helpers."""

from __future__ import annotations

import base64
import sys
from pathlib import Path

from spend_app import native_glass
from spend_app.native_tray import run_on_ui
from spend_app.wealthfront import _wf_attr


def open_in_browser(url: str) -> bool:
    """Hand an already validated URL to the default browser (never a shell)."""
    import webbrowser

    return bool(webbrowser.open(url))


THEME_CHOICES = ("system", "light", "dark")
THEME_ATTRIBUTE = 'data-theme-pref="system"'
HOST_PAGE_METHODS = frozenset(
    {"refresh", "openSettings", "notify", "setUpdate", "setGlass"}
)
LIGHT_BACKGROUND = "#F2F5FA"
DARK_BACKGROUND = "#0B0E14"
# DWMWA_BORDER_COLOR takes a COLORREF, 0x00BBGGRR.
LIGHT_BORDER = 0x00EAE2DC  # #DCE2EA
DARK_BORDER = 0x0036261E  # #1E2636
PERSONALIZE_KEY = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"


def normalize_theme(value: object) -> str:
    text = str(value or "").strip().lower()
    return text if text in THEME_CHOICES else "system"


def system_prefers_dark() -> bool:
    """Windows' app theme (``AppsUseLightTheme`` == 0). Light when unreadable."""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, PERSONALIZE_KEY) as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
    except OSError:
        return False


def resolve_dark(theme_pref: str, system_dark: bool | None = None) -> bool:
    pref = normalize_theme(theme_pref)
    if pref == "system":
        return _wf_attr("system_prefers_dark", system_prefers_dark)() if system_dark is None else bool(system_dark)
    return pref == "dark"


def background_for(dark: bool) -> str:
    return DARK_BACKGROUND if dark else LIGHT_BACKGROUND


def apply_theme_pref(html: str, theme_pref: str) -> str:
    """Stamp the saved theme onto the page's ``<html data-theme-pref>`` attribute."""
    pref = normalize_theme(theme_pref)
    if pref == "system":
        return html
    return html.replace(THEME_ATTRIBUTE, f'data-theme-pref="{pref}"', 1)


def embedded_font_css() -> str:
    """Offline Inter and JetBrains Mono variable fonts as ``@font-face`` rules."""
    fonts_dir = Path(__file__).resolve().parents[1] / "fonts"
    specs = (
        ("Inter", "inter-latin.woff2", "400 800"),
        ("JetBrains Mono", "jetbrains-mono-latin.woff2", "400 700"),
    )
    rules: list[str] = []
    for family, filename, weight_range in specs:
        font_path = fonts_dir / filename
        if not font_path.is_file():
            continue
        b64 = base64.b64encode(font_path.read_bytes()).decode("ascii")
        rules.append(
            f'@font-face{{font-family:"{family}";font-style:normal;'
            f"font-weight:{weight_range};font-display:block;"
            f'src:url("data:font/woff2;base64,{b64}") format("woff2");}}'
        )
    return "".join(rules)


GLASS_ATTRIBUTE = 'data-glass="off"'


def apply_glass_pref(html: str, glass: bool) -> str:
    """Stamp ``data-glass="on"`` on the page so a glass window paints right on
    the first frame. A page without the attribute is served unchanged."""
    if not glass:
        return html
    return html.replace(GLASS_ATTRIBUTE, 'data-glass="on"', 1)


def glass_for_first_paint(bridge) -> bool:
    """Serve the page as glass only when it is wanted and this PC can show it."""
    return bool(bridge.glass_enabled and _wf_attr("native_glass", native_glass).check_support()[0])


def load_ui_html(theme_pref: str = "system", glass: bool = False) -> str:
    """Load wealthfront_ui.html with offline Inter and JetBrains Mono variable fonts embedded.

    ``theme_pref`` replaces the page's ``data-theme-pref="system"`` attribute so
    the saved choice is applied before first paint. A page without it is served
    unchanged. ``glass`` does the same for ``data-glass``.
    """
    html_path = Path(__file__).resolve().parents[1] / "wealthfront_ui.html"
    html = html_path.read_text(encoding="utf-8")
    html = _wf_attr("apply_theme_pref", apply_theme_pref)(html, theme_pref)
    html = _wf_attr("apply_glass_pref", apply_glass_pref)(html, glass)
    return html.replace(
        "/*__EMBEDDED_FONTS__*/",
        _wf_attr("embedded_font_css", embedded_font_css)(),
        1,
    )


def _win32_dwmapi():
    """Return a private ``dwmapi`` WinDLL handle with explicit 64-bit HWND prototypes."""
    import ctypes
    from ctypes import wintypes

    windll = getattr(ctypes, "windll", None)
    loader = getattr(ctypes, "LibraryLoader", None)
    if windll is not None and (loader is None or not isinstance(windll, loader)):
        return windll.dwmapi
    dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    dwmapi.DwmSetWindowAttribute.argtypes = [
        wintypes.HWND,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
    return dwmapi


def _set_theme_chrome(hwnd: int, dark: bool) -> None:
    """Title-bar mode and hairline border for the theme. Safe from any thread."""
    if sys.platform != "win32" or not hwnd:
        return
    try:
        import ctypes

        setter = _win32_dwmapi().DwmSetWindowAttribute
        mode = ctypes.c_int(1 if dark else 0)
        setter(hwnd, 20, ctypes.byref(mode), ctypes.sizeof(mode))
        border = ctypes.c_int(DARK_BORDER if dark else LIGHT_BORDER)
        setter(hwnd, 34, ctypes.byref(border), ctypes.sizeof(border))
    except OSError:
        pass


def _apply_win11_chrome(window, icon_path: Path | None, dark: bool = False) -> int:
    """Enable native Windows 11 rounded corners, themed border, and taskbar icon."""
    if sys.platform != "win32":
        return 0
    hwnd = 0
    try:
        native = getattr(window, "native", None)
        if native is not None and hasattr(native, "Handle"):
            hwnd = int(native.Handle.ToInt64())
            if icon_path is not None and icon_path.is_file():

                def set_icon() -> None:
                    import System.Drawing  # type: ignore[import-not-found]

                    native.Icon = System.Drawing.Icon(str(icon_path))

                # Posted to the UI thread, never a blocking cross-thread set:
                # that deadlocks against the form's own first-show work.
                _wf_attr("run_on_ui", run_on_ui)(native, set_icon)
    except (OSError, AttributeError, RuntimeError):
        hwnd = 0

    if not hwnd:
        return 0

    try:
        import ctypes

        setter = _win32_dwmapi().DwmSetWindowAttribute
        rounded = ctypes.c_int(2)  # DWMWCP_ROUND
        setter(hwnd, 33, ctypes.byref(rounded), ctypes.sizeof(rounded))
    except OSError:
        pass
    _wf_attr("_set_theme_chrome", _set_theme_chrome)(hwnd, dark)
    return hwnd


def _set_window_topmost(window, hwnd_getter, enabled: bool) -> None:
    if sys.platform != "win32":
        window.on_top = enabled
        return

    import ctypes
    from ctypes import wintypes

    hwnd = hwnd_getter()
    if not hwnd:
        raise RuntimeError("The window is not ready to pin")
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    set_position = user32.SetWindowPos
    set_position.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    set_position.restype = wintypes.BOOL
    insert_after = ctypes.c_void_p(-1 if enabled else -2)  # TOPMOST / NOTOPMOST
    # The WebView bridge runs off the UI thread. Queue the change rather than
    # synchronously setting the WinForms TopMost property and deadlocking it.
    flags = 0x0001 | 0x0002 | 0x0010 | 0x4000  # NOSIZE, NOMOVE, NOACTIVATE, ASYNC
    if not set_position(hwnd, insert_after, 0, 0, 0, 0, flags):
        raise ctypes.WinError(ctypes.get_last_error())
