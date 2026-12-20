"""Version and git metadata — computed once at import time."""

import importlib.metadata
import subprocess
import sys
from pathlib import Path

# git is a console program: from a windowed process (pythonw, a frozen .exe) each
# call would flash a console window unless told not to create one.
_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
_FROZEN = bool(getattr(sys, "frozen", False))  # a packaged app has no git checkout


def _get_version() -> str:
    try:
        return importlib.metadata.version("civ6-mcp")
    except importlib.metadata.PackageNotFoundError:
        pass
    # Fallback: read from pyproject.toml (uv run doesn't install metadata)
    pyproject = Path(__file__).resolve().parent.parent.parent / "pyproject.toml"
    if pyproject.exists():
        # pyproject.toml is UTF-8 (the description has an em dash). The locale
        # default cannot decode it on CJK Windows code pages such as GBK.
        for line in pyproject.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("version =") or line.strip().startswith(
                "version="
            ):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return "0.0.0-dev"


def _get_git_sha() -> str:
    if _FROZEN:
        return ""
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
            creationflags=_NO_WINDOW,
        ).strip()
    except Exception:
        return ""


def _get_git_describe() -> str:
    """Full version descriptor: tag + commits-since-tag + SHA + dirty flag.

    Example: ``v1.0.4-3-g2630adb-dirty``
    Falls back to short SHA if no tags exist, or empty string.
    """
    if _FROZEN:
        return ""
    try:
        return subprocess.check_output(
            ["git", "describe", "--tags", "--always", "--dirty"],
            stderr=subprocess.DEVNULL,
            text=True,
            creationflags=_NO_WINDOW,
        ).strip()
    except Exception:
        return ""


VERSION = _get_version()
GIT_SHA = _get_git_sha()
GIT_DESCRIBE = _get_git_describe()
