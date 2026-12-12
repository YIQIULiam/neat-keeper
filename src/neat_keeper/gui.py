"""Native window hosting the bundled desktop UI on WebView2 or WKWebView."""

from __future__ import annotations

import argparse
import re
import secrets
import sys
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING

from .config import Config, load_config

if TYPE_CHECKING:
    from webview.window import Window


def _document(theme: str = "light") -> str:
    """Embed local assets so the native bridge needs no URL or HTTP listener."""
    assets = files("neat_keeper").joinpath("desktop_assets")
    html = assets.joinpath("index.html").read_text(encoding="utf-8")
    if theme == "dark":
        html = html.replace('data-theme="light"', 'data-theme="dark"', 1)
    css = assets.joinpath("style.css").read_text(encoding="utf-8")
    js = assets.joinpath("app.js").read_text(encoding="utf-8")
    nonce = secrets.token_urlsafe(20)
    # The webview bridge uses Function() to build its Python method proxies.
    policy = (
        f"default-src 'none'; script-src 'nonce-{nonce}' 'unsafe-eval'; "
        "style-src 'unsafe-inline'; img-src data:; base-uri 'none'; "
        "form-action 'none'; frame-src 'none'; connect-src 'none'"
    )
    html = html.replace(
        "<head>",
        f'<head><meta http-equiv="Content-Security-Policy" content="{policy}">',
        1,
    )
    html, styles = re.subn(
        r'<link\b[^>]*\bhref="(?:\./)?style\.css"[^>]*>',
        lambda _: f"<style>{css}</style>",
        html,
    )
    html, scripts = re.subn(
        r'<script\b[^>]*\bsrc="(?:\./)?app\.js"[^>]*>\s*</script>',
        lambda _: f'<script nonce="{nonce}">{js}</script>',
        html,
    )
    if (styles, scripts) != (1, 1):
        raise RuntimeError("桌面界面资源不完整，请重新安装 neat-keeper。")
    return html


def _tint_titlebar(window: Window, theme: str) -> None:
    """Keep the system-drawn caption and window controls in the chosen appearance."""
    if window.native is None:
        return
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        dark = wintypes.BOOL(theme == "dark")
        hwnd = wintypes.HWND(window.native.Handle.ToInt64())
        # Older Windows builds may decline this optional caption hint.
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, 20, ctypes.byref(dark), ctypes.sizeof(dark)
        )
    elif sys.platform == "darwin":
        from AppKit import NSAppearance, NSAppearanceNameAqua, NSAppearanceNameDarkAqua
        from PyObjCTools import AppHelper

        name = NSAppearanceNameDarkAqua if theme == "dark" else NSAppearanceNameAqua
        AppHelper.callAfter(
            window.native.setAppearance_, NSAppearance.appearanceNamed_(name)
        )


def run_gui(config: Config) -> None:
    if sys.platform not in ("win32", "darwin"):
        raise RuntimeError("桌面窗口支持 Windows 和 macOS，终端可运行 neat-keeper ui。")
    try:
        import webview
    except ImportError as exc:
        raise RuntimeError(
            "请重新运行 install.bat 或 pip install -e . 安装图形界面依赖。"
        ) from exc

    from .gui_api import DesktopAPI

    def choose_directory() -> str | None:
        if window is None:
            return None
        paths = window.create_file_dialog(webview.FileDialog.FOLDER)
        return paths[0] if paths else None

    bridge = DesktopAPI(config, choose_directory=choose_directory)
    initial = bridge.theme()
    webview.settings["ALLOW_FILE_URLS"] = False
    window = webview.create_window(
        "neat-keeper",
        html=_document(initial),
        width=1180,
        height=800,
        min_size=(700, 520),
        background_color="#1C1C1E" if initial == "dark" else "#F5F5F7",
        text_select=True,
    )
    if window is None:
        raise RuntimeError("无法创建桌面窗口。")

    def set_theme(theme: str) -> dict[str, object]:
        result = bridge.set_theme(theme)
        _tint_titlebar(window, theme)
        return result

    window.events.shown += lambda: _tint_titlebar(window, bridge.theme())
    window.events.closed += bridge.close
    window.expose(
        bridge.overview,
        set_theme,
        bridge.choose_directory,
        bridge.open_config,
        bridge.scan,
        bridge.preview_recycle,
        bridge.preview_undo,
        bridge.set_watch,
        bridge.confirm,
        bridge.cancel_confirmation,
    )
    webview.start(
        gui="edgechromium" if sys.platform == "win32" else "cocoa", private_mode=True
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="neat-keeper 桌面面板")
    parser.add_argument("--config", type=Path, help="YAML 配置文件路径")
    args = parser.parse_args()
    try:
        run_gui(load_config(args.config))
    except Exception as exc:  # noqa: BLE001 - surface startup errors in windowed launchers.
        if sys.stderr is not None:
            print(f"neat-keeper · {exc}", file=sys.stderr)
        elif sys.platform == "win32":
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, str(exc), "neat-keeper", 0x10)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
