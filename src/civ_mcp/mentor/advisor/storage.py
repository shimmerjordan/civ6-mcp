"""Local data of the advisor: where it lives, how big it is, cleaning, backups.

The data folder (default ``~/.civ6-mcp``) holds the match archives, screenshots,
exports, the mentor's own folder (``mentor/``) and ``mentor.toml``. A different
folder is recorded in ``~/.civ6-mcp/gui_settings.json`` (``data_dir``), which
:func:`civ_mcp.sources.paths.get_data_dir` reads, so the MCP server and the panel
agree on it.
"""

from __future__ import annotations

import json
import os
import shutil
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from civ_mcp.mentor.config import AGY_MODES, EFFORTS_BY_KIND, LOG_SCOPES, MCP_PROFILES
from civ_mcp.sources.paths import DEFAULT_DATA_DIR, get_data_dir, get_saves_root_dir

POINTER_FILE = DEFAULT_DATA_DIR / "gui_settings.json"
CLEARABLE = ("captures", "exports", "telemetry", "mcp_autosaves")
# Moved along when the data folder changes. Downloads (tools) live elsewhere.
_MOVED_DIRS = ("matches", "captures", "exports", "mentor")
_MOVED_FILES = ("active_context.json", "session_meta.json", "mentor.toml")
_SKIPPED_IN_MENTOR = ("models", "bin", "cli-workdir", "agy-workdir")


def format_bytes(num: int) -> str:
    if num < 1024:
        return f"{num} B"
    if num < 1024**2:
        return f"{num / 1024:.1f} KB"
    if num < 1024**3:
        return f"{num / 1024**2:.2f} MB"
    return f"{num / 1024**3:.2f} GB"


def scan(paths: list[Path]) -> tuple[int, int]:
    """(file count, bytes) under the given files and folders."""
    count = total = 0
    for p in paths:
        items = [p] if p.is_file() else (p.rglob("*") if p.is_dir() else [])
        for item in items:
            try:
                if item.is_file():
                    total += item.stat().st_size
                    count += 1
            except OSError:
                pass
    return count, total


def _telemetry_paths(data_dir: Path) -> list[Path]:
    paths: list[Path] = []
    for folder in dict.fromkeys([data_dir, DEFAULT_DATA_DIR]):
        if not folder.is_dir():
            continue
        paths += sorted(folder.glob("diary_*.jsonl"))
        for name in ("runs", "gui.log"):
            if (folder / name).exists():
                paths.append(folder / name)
    return paths


def _mcp_autosaves(saves_root: Path) -> list[Path]:
    single = saves_root / "Single"
    return sorted(single.glob("0_MCP_*.Civ6Save")) if single.is_dir() else []


def storage_overview(*, saves_root: Path | None = None) -> dict[str, Any]:
    data_dir = get_data_dir()
    root = saves_root or get_saves_root_dir()
    matches = data_dir / "matches"
    buckets: dict[str, dict[str, Any]] = {}

    def add(
        key: str, label: str, path: Path, paths: list[Path], count: int | None = None
    ) -> None:
        n, size = scan(paths)
        buckets[key] = {
            "label": label,
            "path": str(path),
            "count": n if count is None else count,
            "bytes": size,
            "human": format_bytes(size),
            "clearable": key in CLEARABLE,
        }

    match_count = (
        sum(1 for p in matches.iterdir() if p.is_dir()) if matches.is_dir() else 0
    )
    add("matches", "归档的对局", matches, [matches], match_count)
    add("captures", "游戏截图", data_dir / "captures", [data_dir / "captures"])
    add("exports", "导出的备份和安装包", data_dir / "exports", [data_dir / "exports"])
    add("mentor", "导师的日志和记录", data_dir / "mentor", [data_dir / "mentor"])
    add("telemetry", "日记、遥测和旧窗口日志", data_dir, _telemetry_paths(data_dir))
    add(
        "mcp_autosaves",
        "单机 MCP 临时存档（0_MCP_*）",
        root / "Single",
        _mcp_autosaves(root),
    )
    total = sum(b["bytes"] for b in buckets.values())
    return {
        "data_dir": str(data_dir),
        "default_data_dir": str(DEFAULT_DATA_DIR),
        "custom": data_dir != DEFAULT_DATA_DIR,
        "total_bytes": total,
        "total_human": format_bytes(total),
        "buckets": buckets,
    }


def clear_bucket(bucket: str, *, saves_root: Path | None = None) -> str:
    """Empty one bucket. Never touches real saves, archives or settings."""
    data_dir = get_data_dir()
    removed = 0
    if bucket in ("captures", "exports"):
        folder = data_dir / bucket
        for p in folder.glob("*") if folder.is_dir() else []:
            if p.is_file():
                try:
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
        return f"已删除 {removed} 个文件"
    if bucket == "telemetry":
        for p in _telemetry_paths(data_dir):
            try:
                if p.is_dir():
                    shutil.rmtree(p)
                elif p.name == "gui.log":
                    p.write_text("", encoding="utf-8")
                else:
                    p.unlink()
                removed += 1
            except OSError:
                pass
        return f"已清理 {removed} 项"
    if bucket == "mcp_autosaves":
        for p in _mcp_autosaves(saves_root or get_saves_root_dir()):
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
        return f"已删除 {removed} 个 MCP 临时存档（联机存档和手动存档没动）"
    raise ValueError(f"这一项不能一键清空：{bucket}")


def export_backup() -> Path:
    """A zip of the archives, conversation notes, analysis context and settings."""
    data_dir = get_data_dir()
    out_dir = data_dir / "exports"
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / f"civ6_advisor_backup_{datetime.now():%Y%m%d_%H%M%S}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name in (
            "active_context.json",
            "session_meta.json",
            "gui_settings.json",
            "mentor.toml",
        ):
            for base in dict.fromkeys([data_dir, DEFAULT_DATA_DIR]):
                if (base / name).is_file():
                    zf.write(base / name, arcname=name)
                    break
        matches = data_dir / "matches"
        for p in matches.rglob("*") if matches.is_dir() else []:
            if p.is_file():
                zf.write(p, arcname=p.relative_to(data_dir).as_posix())
    return zip_path


def read_pointer() -> dict[str, Any]:
    try:
        raw = json.loads(POINTER_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def write_pointer(values: dict[str, Any]) -> None:
    POINTER_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = POINTER_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(values, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, POINTER_FILE)


def change_data_dir(new_dir: str) -> tuple[Path, int]:
    """Copy the data to ``new_dir`` (empty = the default folder) and use it from now on.

    Nothing is deleted from the old folder. Returns (new folder, items copied).
    The panel must be reopened to use it.
    """
    raw = new_dir.strip().strip('"')
    target = Path(raw).expanduser() if raw else DEFAULT_DATA_DIR
    if not target.is_absolute():
        raise ValueError("要写完整路径，例如 E:\\Civ6AdvisorData")
    source = get_data_dir()
    if target.resolve() == source.resolve():
        raise ValueError("这就是现在用的文件夹")
    if source.resolve() in target.resolve().parents:
        raise ValueError("新文件夹不能放在现在的数据文件夹里面")
    target.mkdir(parents=True, exist_ok=True)
    copied = 0
    for name in _MOVED_DIRS:
        src = source / name
        if src.is_dir():
            ignore = (
                shutil.ignore_patterns(*_SKIPPED_IN_MENTOR)
                if name == "mentor"
                else None
            )
            shutil.copytree(src, target / name, dirs_exist_ok=True, ignore=ignore)
            copied += 1
    for name in _MOVED_FILES:
        if (source / name).is_file() and not (target / name).exists():
            shutil.copy2(source / name, target / name)
            copied += 1
    pointer = read_pointer()
    if target == DEFAULT_DATA_DIR:
        pointer.pop("data_dir", None)
    else:
        pointer["data_dir"] = str(target)
    write_pointer(pointer)
    return target, copied


def old_window_settings(advisor: Any, local_player: str) -> dict[str, Any]:
    """Settings of the earlier advisor window (gui_settings.json) as mentor.toml changes.

    Used once, when the [advisor] section was never saved. Returns {} when there
    is nothing to take over.
    """
    old = read_pointer()
    if not old or old.get("moved_to_mentor"):
        return {}
    a: dict[str, Any] = {}
    profile = str(old.get("mcp_profile") or "readonly").strip().lower()
    if old.get("read_only") is False:
        profile = "full"
    elif profile == "full":
        profile = "readonly"
    if profile in MCP_PROFILES:
        a["mcp_profile"] = profile
    scope = str(old.get("log_scope") or "").strip().lower()
    if scope in LOG_SCOPES:
        a["log_scope"] = scope
    mode = (
        str(old.get("agy_mode") if old.get("agy_mode") is not None else "turbo")
        .strip()
        .lower()
    )
    if mode in AGY_MODES:
        a["agy_mode"] = mode
    effort = str(old.get("agy_effort") or "").strip().lower()
    if effort in EFFORTS_BY_KIND["agy"]:
        a["agy_effort"] = effort
    for key, field in (
        ("agy_model", "agy_model"),
        ("mcp_server_name", "mcp_server_name"),
    ):
        value = str(old.get(key) or "").strip()
        if value:
            a[field] = value
    if isinstance(old.get("auto_launch_agy"), bool):
        a["auto_launch"] = old["auto_launch_agy"]
    if isinstance(old.get("font_size"), int) and 10 <= old["font_size"] <= 24:
        a["font_size"] = old["font_size"]
    changes: dict[str, Any] = {}
    a = {k: v for k, v in a.items() if getattr(advisor, k, None) != v}
    if a:
        changes["advisor"] = a
    player = str(old.get("local_player") or "").strip()
    if player and not local_player.strip():
        changes["game"] = {"local_player": player}
    return changes


def mark_old_window_settings_moved() -> None:
    pointer = read_pointer()
    if pointer:
        pointer["moved_to_mentor"] = True
        write_pointer(pointer)
