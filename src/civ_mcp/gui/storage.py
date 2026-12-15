"""Historical ``agy`` conversation management and self-managed local storage controls."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from civ_mcp.gui.config import (
    DEFAULT_SETTINGS_PATH,
    _win_no_window_kwargs,
    build_augmented_env,
    find_agy_executable,
    find_gemini_executable,
)
from civ_mcp.sources.paths import (
    DEFAULT_DATA_DIR,
    get_captures_dir,
    get_data_dir,
    get_exports_dir,
    get_matches_dir,
    get_saves_root_dir,
)

_CONV_ROW_RE = re.compile(
    r"^(?P<id>[0-9a-fA-F-]{8,})\s+"
    r"(?P<size>[0-9.]+\s*(?:B|KB|MB|GB))\s+"
    r"(?P<modified>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s+"
    r"(?P<status>\S+)\s*"
    r"(?P<title>.*)$"
)
_CONV_SUMMARY_RE = re.compile(
    r"Saved conversations:\s*(?P<count>\d+)\s*\(total\s*(?P<total>[^)]+)\)",
    re.IGNORECASE,
)
_SAFE_CONV_ID_RE = re.compile(r"^[0-9a-zA-Z_-]{1,64}$")
_GEMINI_SESSION_RE = re.compile(
    r"^\s*(?P<idx>\d+)\.\s+(?P<title>.+?)\s+\((?P<time>[^)]+)\)\s+\[(?P<sid>[0-9a-fA-F-]+)\]\s*$"
)


def _session_meta_path(data_dir: Path | None = None) -> Path:
    return (data_dir or get_data_dir()) / "session_meta.json"


def load_session_meta(data_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    """Load user aliases, notes, pinned flags, and linked match IDs for conversations."""
    path = _session_meta_path(data_dir)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
    except (OSError, ValueError):
        pass
    return {}


def save_session_meta(
    conv_id: str,
    *,
    alias: str | None = None,
    note: str | None = None,
    match_id: str | None = None,
    pinned: bool | None = None,
    data_dir: Path | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Persist user-supplied metadata for a historical ``agy`` conversation."""
    cid = conv_id.strip()
    if not _SAFE_CONV_ID_RE.match(cid):
        return False, f"非法会话 ID: {conv_id}", {}

    meta_map = load_session_meta(data_dir)
    entry = dict(meta_map.get(cid, {}))
    if alias is not None:
        entry["alias"] = alias.strip()
    if note is not None:
        entry["note"] = note.strip()
    if match_id is not None:
        entry["match_id"] = match_id.strip()
    if pinned is not None:
        entry["pinned"] = bool(pinned)
    entry["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    meta_map[cid] = entry

    path = _session_meta_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta_map, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return True, "已保存会话备注与关联", entry


def parse_agy_conversations_output(
    stdout: str,
    meta_map: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Parse ``agy conversations list`` tabular stdout into structured records."""
    meta = meta_map or {}
    total_count = 0
    total_size = "0 B"
    items: list[dict[str, Any]] = []

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        ms = _CONV_SUMMARY_RE.search(line)
        if ms:
            total_count = int(ms.group("count"))
            total_size = ms.group("total").strip()
            continue
        mr = _CONV_ROW_RE.match(line)
        if not mr:
            continue
        cid = mr.group("id")
        m = meta.get(cid, {})
        items.append(
            {
                "id": cid,
                "size": mr.group("size").strip(),
                "modified": mr.group("modified").strip(),
                "status": mr.group("status").strip(),
                "title": mr.group("title").strip() or "(untitled)",
                "alias": str(m.get("alias", "") or ""),
                "note": str(m.get("note", "") or ""),
                "match_id": str(m.get("match_id", "") or ""),
                "pinned": bool(m.get("pinned", False)),
            }
        )

    # Pinned conversations float to the top while preserving CLI sort order within groups
    items.sort(key=lambda x: (0 if x["pinned"] else 1))
    return {
        "total_count": total_count or len(items),
        "total_size": total_size,
        "conversations": items,
    }


def list_agy_conversations(
    *,
    sort: str = "age",
    limit: int = 0,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """List saved ``agy`` historical conversations enriched with local aliases/match links."""
    agy = find_agy_executable()
    if not agy:
        return {
            "installed": False,
            "total_count": 0,
            "total_size": "0 B",
            "conversations": [],
            "error": "未检测到 agy CLI",
        }

    sort_key = "size" if sort == "size" else "age"
    cmd = [agy, "conversations", "list", "--sort", sort_key, "--limit", str(max(0, int(limit)))]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            env=build_augmented_env(),
            **_win_no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "installed": True,
            "total_count": 0,
            "total_size": "0 B",
            "conversations": [],
            "error": str(exc),
        }

    if proc.returncode != 0:
        return {
            "installed": True,
            "total_count": 0,
            "total_size": "0 B",
            "conversations": [],
            "error": (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip(),
        }

    parsed = parse_agy_conversations_output(proc.stdout or "", load_session_meta(data_dir))
    parsed["installed"] = True
    return parsed


def compact_agy_conversations(
    conv_ids: list[str] | None = None,
    *,
    delete_backups: bool = False,
) -> tuple[bool, str]:
    """Run ``agy conversations compact`` on specific IDs or delete pre-compact backups."""
    agy = find_agy_executable()
    if not agy:
        return False, "未找到 agy CLI"
    cmd = [agy, "conversations", "compact", "-y"]
    if delete_backups:
        cmd.append("--delete-backups")
    for cid in conv_ids or []:
        cid_s = cid.strip()
        if not _SAFE_CONV_ID_RE.match(cid_s):
            return False, f"非法会话 ID: {cid}"
        cmd.append(cid_s)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            env=build_augmented_env(),
            **_win_no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"压缩失败: {exc}"
    out = (proc.stdout or proc.stderr or "").strip()
    if proc.returncode != 0:
        return False, out or f"agy conversations compact 失败 (code {proc.returncode})"
    return True, out or ("已清理压缩备份" if delete_backups else "已完成会话压缩")


def clean_agy_conversations(
    conv_ids: list[str] | None = None,
    *,
    older_than: str | None = None,
    keep_recent: int | None = None,
    data_dir: Path | None = None,
) -> tuple[bool, str]:
    """Delete specific or old ``agy`` conversations and prune orphaned local metadata."""
    agy = find_agy_executable()
    if not agy:
        return False, "未找到 agy CLI"
    cmd = [agy, "conversations", "clean", "-y"]
    if older_than:
        ot = older_than.strip()
        if not re.match(r"^\d+[hdwm]$", ot):
            return False, f"非法时间格式 '{older_than}'（示例: 7d, 24h, 2w）"
        cmd.extend(["--older-than", ot])
    if keep_recent is not None and keep_recent > 0:
        cmd.extend(["--keep-recent", str(int(keep_recent))])
    valid_ids: list[str] = []
    for cid in conv_ids or []:
        cid_s = cid.strip()
        if not _SAFE_CONV_ID_RE.match(cid_s):
            return False, f"非法会话 ID: {cid}"
        valid_ids.append(cid_s)
        cmd.append(cid_s)
    if not valid_ids and not older_than and not keep_recent:
        return False, "请指定要删除的会话 ID 或清理条件"

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            env=build_augmented_env(),
            **_win_no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"删除会话失败: {exc}"
    out = (proc.stdout or proc.stderr or "").strip()
    if proc.returncode != 0:
        return False, out or f"agy conversations clean 失败 (code {proc.returncode})"

    if valid_ids:
        meta_map = load_session_meta(data_dir)
        changed = False
        for cid in valid_ids:
            if cid in meta_map:
                del meta_map[cid]
                changed = True
        if changed:
            p = _session_meta_path(data_dir)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(meta_map, ensure_ascii=False, indent=2), encoding="utf-8")

    return True, out or "已删除所选历史会话"


def parse_gemini_sessions_output(
    stdout: str,
    meta_map: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Parse ``gemini --list-sessions`` output into unified conversation records."""
    meta = meta_map or {}
    items: list[dict[str, Any]] = []
    for raw_line in stdout.splitlines():
        m = _GEMINI_SESSION_RE.match(raw_line)
        if not m:
            continue
        idx = m.group("idx").strip()
        sid = m.group("sid").strip()
        meta_entry = meta.get(sid) or meta.get(idx) or {}
        items.append(
            {
                "id": sid,
                "resume_arg": idx,
                "provider": "gemini",
                "size": "Gemini",
                "modified": m.group("time").strip(),
                "status": f"#{idx}",
                "title": m.group("title").strip() or "(untitled)",
                "alias": str(meta_entry.get("alias", "") or ""),
                "note": str(meta_entry.get("note", "") or ""),
                "match_id": str(meta_entry.get("match_id", "") or ""),
                "pinned": bool(meta_entry.get("pinned", False)),
            }
        )
    items.sort(key=lambda x: (0 if x["pinned"] else 1))
    return {
        "provider": "gemini",
        "total_count": len(items),
        "total_size": "独立额度",
        "conversations": items,
    }


def list_gemini_sessions(
    *,
    working_dir: str | Path | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """List saved Gemini CLI sessions for the current workspace."""
    gemini = find_gemini_executable()
    if not gemini:
        return {
            "provider": "gemini",
            "installed": False,
            "total_count": 0,
            "total_size": "0 B",
            "conversations": [],
            "error": "未检测到 Gemini CLI（可执行 npm install -g @google/gemini-cli）",
        }
    cwd = str(working_dir) if working_dir and Path(working_dir).exists() else None
    try:
        proc = subprocess.run(
            [gemini, "--list-sessions", "--skip-trust"],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            env=build_augmented_env(),
            **_win_no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "provider": "gemini",
            "installed": True,
            "total_count": 0,
            "total_size": "0 B",
            "conversations": [],
            "error": str(exc),
        }

    combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    if proc.returncode != 0:
        if "Please set an Auth method" in combined or proc.returncode == 41:
            return {
                "provider": "gemini",
                "installed": True,
                "total_count": 0,
                "total_size": "待登录",
                "conversations": [],
                "error": "Gemini CLI 尚未登录 Google 账号。点击顶部「✨ Gemini」并在终端完成一次 Google 登录即可。",
            }
        return {
            "provider": "gemini",
            "installed": True,
            "total_count": 0,
            "total_size": "0 B",
            "conversations": [],
            "error": combined[:300] or f"exit {proc.returncode}",
        }

    parsed = parse_gemini_sessions_output(proc.stdout or "", load_session_meta(data_dir))
    parsed["installed"] = True
    return parsed


def delete_gemini_session(
    index_str: str,
    *,
    working_dir: str | Path | None = None,
) -> tuple[bool, str]:
    """Delete a Gemini CLI session by its numeric index."""
    idx = (index_str or "").strip()
    if not idx.isdigit():
        return False, f"非法 Gemini 会话索引: {index_str}"
    gemini = find_gemini_executable()
    if not gemini:
        return False, "未找到 Gemini CLI"
    cwd = str(working_dir) if working_dir and Path(working_dir).exists() else None
    try:
        proc = subprocess.run(
            [gemini, "--delete-session", idx, "--skip-trust"],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            env=build_augmented_env(),
            **_win_no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"删除 Gemini 会话失败: {exc}"
    out = (proc.stdout or proc.stderr or "").strip()
    if proc.returncode != 0:
        return False, out or f"gemini --delete-session 失败 (code {proc.returncode})"
    return True, out or f"已删除 Gemini 会话 #{idx}"


# ---------------------------------------------------------------------------
# Local Storage Inspection, Cleanup, Export & Migration
# ---------------------------------------------------------------------------


def _scan_files(paths: list[Path]) -> tuple[int, int]:
    count = 0
    total = 0
    for p in paths:
        if p.is_file():
            try:
                total += p.stat().st_size
                count += 1
            except OSError:
                pass
        elif p.is_dir():
            for sub in p.rglob("*"):
                if sub.is_file():
                    try:
                        total += sub.stat().st_size
                        count += 1
                    except OSError:
                        pass
    return count, total


def _format_bytes(num: int) -> str:
    if num < 1024:
        return f"{num} B"
    if num < 1024 * 1024:
        return f"{num / 1024:.1f} KB"
    if num < 1024 * 1024 * 1024:
        return f"{num / (1024 * 1024):.2f} MB"
    return f"{num / (1024 * 1024 * 1024):.2f} GB"


def _telemetry_paths(data_dir: Path) -> list[Path]:
    candidates: list[Path] = []
    dirs = {data_dir}
    if DEFAULT_DATA_DIR != data_dir:
        dirs.add(DEFAULT_DATA_DIR)
    for d in dirs:
        if not d.exists():
            continue
        candidates.extend(d.glob("diary_*.jsonl"))
        runs = d / "runs"
        if runs.exists():
            candidates.append(runs)
        glog = d / "gui.log"
        if glog.exists():
            candidates.append(glog)
    return candidates


def get_storage_overview(
    *,
    data_dir: Path | None = None,
    saves_dir: Path | None = None,
    include_agy: bool = True,
) -> dict[str, Any]:
    """Compute disk usage and file counts across all managed local storage buckets."""
    ddir = data_dir or get_data_dir()
    mdir = ddir / "matches"
    cdir = ddir / "captures"
    edir = ddir / "exports"
    sroot = saves_dir or get_saves_root_dir()

    m_count = len([p for p in mdir.iterdir() if p.is_dir()]) if mdir.exists() else 0
    _, m_bytes = _scan_files([mdir]) if mdir.exists() else (0, 0)

    c_count, c_bytes = _scan_files([cdir]) if cdir.exists() else (0, 0)
    e_count, e_bytes = _scan_files([edir]) if edir.exists() else (0, 0)
    t_count, t_bytes = _scan_files(_telemetry_paths(ddir))

    mcp_saves = list((sroot / "Single").glob("0_MCP_*.Civ6Save")) if (sroot / "Single").exists() else []
    s_count, s_bytes = _scan_files(mcp_saves)

    agy_summary = (
        list_agy_conversations(limit=1, data_dir=ddir)
        if include_agy
        else {"total_count": 0, "total_size": "—"}
    )

    total_local = m_bytes + c_bytes + e_bytes + t_bytes + s_bytes
    return {
        "data_dir": str(ddir),
        "default_data_dir": str(DEFAULT_DATA_DIR),
        "saves_root": str(sroot),
        "total_local_bytes": total_local,
        "total_local_human": _format_bytes(total_local),
        "buckets": {
            "matches": {
                "label": "已归档对局快照",
                "path": str(mdir),
                "count": m_count,
                "bytes": m_bytes,
                "human": _format_bytes(m_bytes),
            },
            "captures": {
                "label": "游戏截屏缓存",
                "path": str(cdir),
                "count": c_count,
                "bytes": c_bytes,
                "human": _format_bytes(c_bytes),
            },
            "exports": {
                "label": "导出备份文件",
                "path": str(edir),
                "count": e_count,
                "bytes": e_bytes,
                "human": _format_bytes(e_bytes),
            },
            "telemetry": {
                "label": "日记 / 遥测 / GUI 日志",
                "path": str(ddir),
                "count": t_count,
                "bytes": t_bytes,
                "human": _format_bytes(t_bytes),
            },
            "mcp_autosaves": {
                "label": "单机 MCP 临时存档 (0_MCP_*)",
                "path": str(sroot / "Single"),
                "count": s_count,
                "bytes": s_bytes,
                "human": _format_bytes(s_bytes),
            },
            "agy_conversations": {
                "label": "agy 历史会话存储",
                "count": agy_summary.get("total_count", 0),
                "human": agy_summary.get("total_size", "0 B"),
            },
        },
    }


def clear_storage_bucket(
    bucket: str,
    *,
    data_dir: Path | None = None,
    saves_dir: Path | None = None,
) -> tuple[bool, str]:
    """Safely clean one local storage bucket without touching real game saves or settings."""
    ddir = data_dir or get_data_dir()
    sroot = saves_dir or get_saves_root_dir()
    removed = 0

    if bucket == "captures":
        cdir = ddir / "captures"
        if cdir.exists():
            for p in cdir.glob("*"):
                if p.is_file():
                    try:
                        p.unlink()
                        removed += 1
                    except OSError:
                        pass
        return True, f"已清理 {removed} 张截图缓存"

    if bucket == "exports":
        edir = ddir / "exports"
        if edir.exists():
            for p in edir.glob("*"):
                if p.is_file():
                    try:
                        p.unlink()
                        removed += 1
                    except OSError:
                        pass
        return True, f"已清理 {removed} 个导出备份文件"

    if bucket == "telemetry":
        for p in _telemetry_paths(ddir):
            try:
                if p.name == "gui.log" and p.is_file():
                    p.write_text("", encoding="utf-8")
                    removed += 1
                elif p.is_file():
                    p.unlink()
                    removed += 1
                elif p.is_dir():
                    shutil.rmtree(p)
                    removed += 1
            except OSError:
                pass
        return True, f"已清理 {removed} 项遥测/日记/日志数据"

    if bucket == "mcp_autosaves":
        sdir = sroot / "Single"
        if sdir.exists():
            for p in sdir.glob("0_MCP_*.Civ6Save"):
                try:
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
        return True, f"已清理 {removed} 个单机 MCP 临时存档（未动联机及手动存档）"

    return False, f"不支持直接一键清空的存储项: {bucket}"


def export_data_backup(data_dir: Path | None = None) -> tuple[bool, str, Path | None]:
    """Export archived matches, session metadata, context, and GUI config to a ZIP archive."""
    ddir = data_dir or get_data_dir()
    edir = ddir / "exports"
    edir.mkdir(parents=True, exist_ok=True)
    zip_path = edir / f"civ6_advisor_backup_{datetime.now():%Y%m%d_%H%M%S}.zip"

    added = 0
    try:
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for fname in ("active_context.json", "session_meta.json", "gui_settings.json"):
                for base in (ddir, DEFAULT_DATA_DIR):
                    cand = base / fname
                    if cand.exists() and cand.is_file():
                        zf.write(cand, arcname=fname)
                        added += 1
                        break
            mdir = ddir / "matches"
            if mdir.exists():
                for p in mdir.rglob("*"):
                    if p.is_file():
                        rel = p.relative_to(ddir).as_posix()
                        zf.write(p, arcname=rel)
                        added += 1
    except OSError as exc:
        return False, f"导出备份失败: {exc}", None

    size_s = _format_bytes(zip_path.stat().st_size)
    return True, f"已导出备份 ({added} 个文件, {size_s}): {zip_path}", zip_path


def migrate_data_dir(
    new_dir_str: str,
    *,
    copy_existing: bool = True,
    old_dir: Path | None = None,
) -> tuple[bool, str, Path | None]:
    """Validate and switch the local data storage directory (non-destructively copying data)."""
    raw = (new_dir_str or "").strip()
    if not raw:
        target = DEFAULT_DATA_DIR
    else:
        target = Path(raw).expanduser()
        if not target.is_absolute():
            return False, "数据目录必须是绝对路径（例如 E:\\Civ6AdvisorData）", None

    src = old_dir or get_data_dir()
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, f"无法创建目标目录 {target}: {exc}", None

    copied = 0
    if copy_existing and src.resolve() != target.resolve() and src.exists():
        for folder_name in ("matches", "captures", "exports"):
            s_sub = src / folder_name
            if s_sub.exists() and s_sub.is_dir():
                shutil.copytree(s_sub, target / folder_name, dirs_exist_ok=True)
                copied += 1
        for fname in ("active_context.json", "session_meta.json"):
            s_file = src / fname
            if s_file.exists() and s_file.is_file() and not (target / fname).exists():
                shutil.copy2(s_file, target / fname)
                copied += 1

    msg = f"已切换数据目录为 {target}" + (f"（已同步迁移 {copied} 项数据）" if copied else "")
    return True, msg, target


def open_folder_in_os(path: Path) -> tuple[bool, str]:
    """Open a local directory in the OS file manager."""
    target = path if path.is_dir() else path.parent
    if not target.exists():
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return False, f"目录不存在且无法创建: {exc}"
    try:
        if sys.platform == "win32":
            os.startfile(str(target))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target)])
        return True, f"已打开目录: {target}"
    except Exception as exc:
        return False, f"打开目录失败: {exc}"
