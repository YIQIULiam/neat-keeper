# neat-keeper 0.3.0

[![CI](https://github.com/YIQIULiam/neat-keeper/actions/workflows/ci.yml/badge.svg)](https://github.com/YIQIULiam/neat-keeper/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/YIQIULiam/neat-keeper?color=18825b)](https://github.com/YIQIULiam/neat-keeper/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-slate.svg)](LICENSE)
[![Platform: Windows | macOS](https://img.shields.io/badge/Platform-Windows_%7C_macOS-0078d4)](https://github.com/YIQIULiam/neat-keeper/releases)

[简体中文](README.md) | English

A safety-first local file organizer and disk cleanup toolkit for **Windows and macOS**. Preview rule-based file archiving, duplicate files, large files, and stale developer/system caches across a Desktop GUI, an interactive Textual TUI, a system-tray daemon, or the CLI. Deletions always move items to the OS Recycle Bin / Trash after re-verification, and archiving/renaming batches support full SQLite-backed **Undo**.

![neat-keeper Desktop Workspace Overview (demo data)](docs/overview.png)

![Large File Radar selection & Recycle Bin review bar (demo data)](docs/review.png)

## 30-Second Quick Start (Windows)

**Option 1 — Portable Windows Suite (No Python Required)**

1. Download `neat-keeper-v*-windows-x64.zip` from [**GitHub Releases**](https://github.com/YIQIULiam/neat-keeper/releases) and extract the entire `neat-keeper` folder.
2. Double-click **`neat-keeper-gui.exe`** to open the desktop control panel, or **`neat-keeper-tray.exe`** to start the background tray watcher (defaults to safe preview mode). `neat-keeper.exe` provides the CLI and Textual TUI.

**Option 2 — Install from Source (Windows)**

1. Install Python **3.10+** and clone or extract this repository.
2. Double-click **`install.bat`** to create a local `.venv` and install dependencies.
3. Double-click **`启动控制面板.bat`** to open the desktop GUI, or **`启动托盘守护.bat`** for the system tray watcher.

## macOS & CLI Installation

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
neat-keeper gui      # Open native WKWebView desktop panel
neat-keeper ui       # Open interactive Textual terminal UI
```

## Four Interfaces, One Safety Model

- **Desktop Panel (`neat-keeper gui` / `neat-keeper-gui.exe`):** Light & dark themes, disk usage overview, live watcher status, Large File Radar (Top 50 files & empty folders), SHA-256 Duplicate Finder (always preserves the newest copy per group), and Deep Cache Cleaner. Scanning, filtering, and previewing never touch your files—items move to the OS Recycle Bin / Trash only after explicit confirmation.
- **Terminal TUI (`neat-keeper ui`):** Full keyboard-driven workflow (`F1`–`F5` tabs, `Space` to toggle, `A` to select safe candidates, `Enter` to review before recycling, `Esc` to cancel).
- **System Tray (`neat-keeper tray` / `neat-keeper-tray.exe`):** Green icon when watching (preview by default, `--execute` for live organization), gray when paused. One-click organize, batch undo, and login autostart (`neat-keeper autostart --enable`).
- **CLI (`neat-keeper --help`):** Every command defaults to **dry-run** unless `--execute` is passed explicitly.

## Key CLI Commands

| Command | Purpose |
| --- | --- |
| `neat-keeper init` | Guided first-run directory discovery and `~/.neat-keeper/config.yaml` setup |
| `neat-keeper organize` / `neat-keeper organize --execute` | Preview or execute a single organization pass over watched folders |
| `neat-keeper watch --background` | Run continuous preview watcher in background (`--execute` for live mode, `--stop` to stop) |
| `neat-keeper clean-dev ./project --days 45` | Preview stale build/project caches older than 45 days (`--execute` to confirm & recycle) |
| `neat-keeper dedup ./photos` | Group exact duplicates by size → 4 KiB hash → full SHA-256 |
| `neat-keeper large ./data` | List top 30 largest files and empty subdirectories |
| `neat-keeper undo` / `neat-keeper undo --batch ID --execute` | Preview or roll back archived moves and smart renames |

## Safety & Privacy Guarantees

- **Dry-run by default:** Protected system directories, `.git` trees, symlinks, Windows junctions, and reparse points are skipped automatically. Targets and retained duplicate originals are re-verified immediately before moving to the Recycle Bin / Trash.
- **Smart Rename (Offline by default, optional AI):** Built-in local rules normalize screenshots, dated PDFs/invoices, and duplicate download suffixes into `YYYY-MM-DD_title.ext` (fully reversible via `undo`). Optional OpenAI-compatible AI naming is **disabled by default** and never runs during previews.

## Running Tests

```sh
python -m pip install -e ".[test]"
python -m pytest -q
```

The test suite runs completely offline without requiring a desktop session or API keys, covering Textual headless flows, safety checks, duplicate re-verification, tray actions, simulated Windows Registry / macOS LaunchAgent autostart, and batch undo.

## License

Released under the [MIT License](LICENSE).
