"""Cross-platform path discovery for Civ 6 logs, saves, mods, and captures."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path

from civ_mcp.settings import (
    CAPTURES_DIR_ENV,
    DATA_DIR_ENV,
    LOGS_DIR_ENV,
    SAVES_DIR_ENV,
)

DEFAULT_DATA_DIR = Path.home() / ".civ6-mcp"


def _windows_documents_dir() -> Path:
    """Resolve the user's real Windows Documents folder (handles relocated E:\\Documents, OneDrive, etc.)."""
    if sys.platform == "win32":
        # 1. Registry User Shell Folders / Shell Folders ("Personal")
        try:
            import winreg

            for subkey in (
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders",
            ):
                try:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as key:
                        raw, _ = winreg.QueryValueEx(key, "Personal")
                        expanded = os.path.expandvars(str(raw)).strip()
                        if expanded:
                            p = Path(expanded)
                            if p.exists():
                                return p
                except OSError:
                    continue
        except Exception:
            pass

        # 2. Shell32 SHGetFolderPathW(CSIDL_PERSONAL = 5)
        try:
            import ctypes

            buf = ctypes.create_unicode_buffer(260)
            if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buf) == 0:
                p = Path(buf.value)
                if p.exists():
                    return p
        except Exception:
            pass

    return Path.home() / "Documents"


def get_logs_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Return the Civ 6 Logs directory (respecting ``CIV_MCP_LOGS_DIR``)."""
    env = os.environ if environ is None else environ
    override = env.get(LOGS_DIR_ENV, "").strip()
    if override:
        return Path(override).expanduser()

    if sys.platform == "win32":
        local_app = env.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local_app) / "Firaxis Games" / "Sid Meier's Civilization VI" / "Logs"
    if sys.platform == "darwin":
        return (
            Path.home()
            / "Library"
            / "Application Support"
            / "Sid Meier's Civilization VI"
            / "Logs"
        )
    return (
        Path.home()
        / ".local"
        / "share"
        / "aspyr-media"
        / "Sid Meier's Civilization VI"
        / "Logs"
    )


def get_user_game_data_dir() -> Path:
    """Return the Civ 6 user data root (containing Saves/ and Mods/)."""
    if sys.platform == "win32":
        return _windows_documents_dir() / "My Games" / "Sid Meier's Civilization VI"
    if sys.platform == "darwin":
        return (
            Path.home()
            / "Library"
            / "Application Support"
            / "Sid Meier's Civilization VI"
            / "Sid Meier's Civilization VI"
        )
    return (
        Path.home()
        / ".local"
        / "share"
        / "aspyr-media"
        / "Sid Meier's Civilization VI"
    )


def get_saves_root_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Return the Civ 6 Saves root directory (containing ``Single/`` and ``Multi/``)."""
    env = os.environ if environ is None else environ
    override = env.get(SAVES_DIR_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return get_user_game_data_dir() / "Saves"


def get_mods_dir() -> Path:
    """Return the local Civ 6 Mods directory."""
    return get_user_game_data_dir() / "Mods"


def get_data_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Return the user-configurable local data directory (default ``~/.civ6-mcp``).

    Resolution priority:
    1. ``CIV_MCP_DATA_DIR`` environment variable
    2. ``data_dir`` field saved in ``~/.civ6-mcp/gui_settings.json`` (if set)
    3. ``~/.civ6-mcp``
    """
    env = os.environ if environ is None else environ
    override = env.get(DATA_DIR_ENV, "").strip()
    if override:
        return Path(override).expanduser()

    settings_file = DEFAULT_DATA_DIR / "gui_settings.json"
    if settings_file.exists():
        try:
            raw = json.loads(settings_file.read_text(encoding="utf-8"))
            custom = str(raw.get("data_dir", "")).strip() if isinstance(raw, dict) else ""
            if custom:
                return Path(custom).expanduser()
        except (OSError, ValueError):
            pass

    return DEFAULT_DATA_DIR


def get_matches_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Return directory storing archived Civ 6 match log snapshots."""
    return get_data_dir(environ) / "matches"


def get_exports_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Return directory storing user-exported backups and briefings."""
    return get_data_dir(environ) / "exports"


def get_captures_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Return directory for saved advisor screenshots."""
    env = os.environ if environ is None else environ
    override = env.get(CAPTURES_DIR_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return get_data_dir(environ) / "captures"
