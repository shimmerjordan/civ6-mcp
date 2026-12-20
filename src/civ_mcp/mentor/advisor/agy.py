"""Antigravity's ``agy`` CLI: start it in the panel's terminal, register the
civ6-mcp server with it, read its models, account and saved conversations.

The command shapes (``agy mcp add``, ``agy models``, ``agy conversations ...``)
are the ones the earlier advisor window used.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from civ_mcp.mentor import winutil
from civ_mcp.mentor.config import EFFORTS_BY_KIND, MentorConfig
from civ_mcp.mentor.llm.cli_backend import resolve_agy_cli

# Values that end up on a PowerShell command line: nothing a shell would interpret.
_SAFE_VALUE_RE = re.compile(r"^[A-Za-z0-9._:/@+-]{1,128}$")
SAFE_CONV_ID_RE = re.compile(r"^[0-9A-Za-z_-]{1,64}$")
_OLDER_THAN_RE = re.compile(r"^\d{1,4}[hdwm]$")
_EMAIL_RE = re.compile(
    r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9-])[A-Za-z0-9.-]*(\.[A-Za-z]{2,})"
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

UTF8_INIT = (
    "chcp 65001 > $null; "
    "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; "
    "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
    "$OutputEncoding = [System.Text.Encoding]::UTF8"
)
PROFILE_TEXT = {"readonly": "只读", "compact": "只读精简", "full": "全部工具"}


def find_agy(cfg: MentorConfig) -> str | None:
    provider = cfg.providers.get("agy")
    configured = provider.cli if provider is not None and provider.kind == "agy" else ""
    return resolve_agy_cli(configured)[0]


def agy_workdir(cfg: MentorConfig) -> Path:
    """agy runs in an empty folder of its own: in turbo mode it writes files there without asking."""
    path = cfg.data_dir / "agy-workdir"
    path.mkdir(parents=True, exist_ok=True)
    return path


def augmented_env(
    agy: str | None, base: dict[str, str] | None = None
) -> dict[str, str]:
    """Environment for agy and the terminal: agy's folder on PATH, UTF-8, a colour terminal.

    PyInstaller's own variables are dropped, so a ``CivMentor.exe mcp`` that agy starts
    from this environment runs as a fresh program.
    """
    env = {
        k: v
        for k, v in (os.environ if base is None else base).items()
        if not k.startswith("_PYI_") and k != "_MEIPASS2"
    }
    if agy:
        folder = str(Path(agy).parent)
        parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
        if folder.lower() not in {p.lower() for p in parts}:
            env["PATH"] = os.pathsep.join([folder, *parts])
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env["TERM"] = env.get("TERM") or "xterm-256color"
    env.setdefault("COLORTERM", "truecolor")
    return env


def _run(
    cfg: MentorConfig, argv: list[str], timeout: float
) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        cwd=str(agy_workdir(cfg)),
        env=augmented_env(argv[0]),
        creationflags=winutil.CREATE_NO_WINDOW if winutil.IS_WINDOWS else 0,
    )


def _output(proc: subprocess.CompletedProcess) -> str:
    return (proc.stdout or proc.stderr or "").strip()


def mask_email(text: str) -> str:
    """ "alice@example.com" -> "a***@e***.com": the panel may end up in a shared screenshot."""
    return _EMAIL_RE.sub(lambda m: f"{m.group(1)}***@{m.group(2)}***{m.group(3)}", text)


# ---------------------------------------------------------------------------
# The civ6-mcp server agy talks to
# ---------------------------------------------------------------------------


def mcp_server_command(profile: str) -> list[str]:
    """How agy starts the civ6-mcp server: this same program, so nothing else needs installing."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "mcp", "--profile", profile]
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").exists():
        exe = exe.with_name("python.exe")
    return [str(exe), "-m", "civ_mcp", "--profile", profile]


def mcp_env(cfg: MentorConfig) -> dict[str, str]:
    """Settings the civ6-mcp server reads from its environment (see civ_mcp.settings)."""
    from civ_mcp.sources.paths import DEFAULT_DATA_DIR, get_data_dir

    a = cfg.advisor
    env: dict[str, str] = {}
    if a.mcp_profile != "full":
        env["CIV_MCP_READ_ONLY"] = "1"
    env["CIV_MCP_LOG_SCOPE"] = a.log_scope
    if cfg.game.local_player.strip():
        env["CIV_MCP_LOCAL_PLAYER"] = cfg.game.local_player.strip()
    if cfg.game.logs_dir.strip():
        env["CIV_MCP_LOGS_DIR"] = cfg.game.logs_dir.strip()
    data_dir = get_data_dir()
    if data_dir != DEFAULT_DATA_DIR:
        env["CIV_MCP_DATA_DIR"] = str(data_dir)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def build_mcp_add_args(cfg: MentorConfig, agy: str) -> list[str]:
    cmd = [agy, "mcp", "add"]
    for key, value in mcp_env(cfg).items():
        cmd += ["--env", f"{key}={value}"]
    return cmd + [
        cfg.advisor.mcp_server_name,
        "--",
        *mcp_server_command(cfg.advisor.mcp_profile),
    ]


def sync_mcp(cfg: MentorConfig) -> str:
    """Register (or update) the civ6-mcp server in agy; returns what happened."""
    agy = find_agy(cfg)
    if not agy:
        raise RuntimeError("没有找到 agy 命令：先安装 Antigravity")
    try:
        proc = _run(cfg, build_mcp_add_args(cfg, agy), 30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"运行 agy mcp add 失败：{exc}") from exc
    if proc.returncode != 0:
        raise RuntimeError(
            _output(proc)[:500] or f"agy mcp add 出错（代码 {proc.returncode}）"
        )
    a = cfg.advisor
    return (
        f"已把 civ6-mcp 注册到 agy（名字 {a.mcp_server_name}，"
        f"{PROFILE_TEXT.get(a.mcp_profile, a.mcp_profile)}，视野 {a.log_scope}）"
    )


# ---------------------------------------------------------------------------
# Starting agy in the terminal
# ---------------------------------------------------------------------------


def _checked(value: str, what: str, pattern: re.Pattern = _SAFE_VALUE_RE) -> str:
    value = value.strip()
    if not pattern.match(value):
        raise ValueError(f"{what} {value!r} 含有不允许的字符")
    return value


def agy_args(cfg: MentorConfig, resume_id: str | None = None) -> list[str]:
    """agy's options from the advisor settings."""
    a = cfg.advisor
    args: list[str] = []
    if a.agy_mode == "turbo":
        args.append("--dangerously-skip-permissions")
    elif a.agy_mode:
        args += ["--mode", _checked(a.agy_mode, "模式")]
    if resume_id:
        args += ["--resume", _checked(resume_id, "会话", SAFE_CONV_ID_RE)]
    if a.agy_model:
        args += ["--model", _checked(a.agy_model, "模型")]
    if a.agy_effort:
        if a.agy_effort not in EFFORTS_BY_KIND["agy"]:
            raise ValueError(f"思考强度 {a.agy_effort!r} 不对")
        args += ["--effort", a.agy_effort]
    return args


def ps_quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def terminal_argv(
    cfg: MentorConfig,
    *,
    start_agy: bool,
    resume_id: str | None = None,
    agy: str | None = None,
) -> list[str]:
    """The terminal's command: a shell, with agy started in it when asked."""
    if sys.platform == "win32":
        command = UTF8_INIT
        if start_agy or resume_id:
            parts = [agy or "agy", *agy_args(cfg, resume_id)]
            command += "; & " + " ".join(ps_quote(p) for p in parts)
        return ["powershell.exe", "-NoLogo", "-NoExit", "-Command", command]
    shell = os.environ.get("SHELL", "/bin/bash")
    if start_agy or resume_id:
        cmd = " ".join(
            shlex.quote(p) for p in [agy or "agy", *agy_args(cfg, resume_id)]
        )
        return [shell, "-i", "-c", f"{cmd}; exec {shlex.quote(shell)} -i"]
    return [shell, "-i"]


# ---------------------------------------------------------------------------
# Models and account
# ---------------------------------------------------------------------------


def parse_models(stdout: str) -> list[tuple[str, str]]:
    """``agy models`` prints one model per line: "id<TAB>label"."""
    models = []
    for line in stdout.splitlines():
        model_id, _, label = line.strip().partition("\t")
        model_id = model_id.strip()
        if model_id and " " not in model_id:
            models.append((model_id, label.strip() or model_id))
    return models


def list_models(cfg: MentorConfig) -> list[tuple[str, str]]:
    agy = find_agy(cfg)
    if not agy:
        raise RuntimeError("没有找到 agy 命令：先安装 Antigravity")
    proc = _run(cfg, [agy, "models"], 30)
    if proc.returncode != 0:
        raise RuntimeError(_output(proc)[:300] or "agy models 失败")
    return parse_models(proc.stdout or "")


def account_summary(cfg: MentorConfig) -> dict[str, Any]:
    """``agy login --status`` and ``agy usage``, with e-mail addresses masked."""
    agy = find_agy(cfg)
    if not agy:
        return {"installed": False, "account": "没有安装 agy", "usage": []}
    try:
        account = (
            mask_email(_output(_run(cfg, [agy, "login", "--status"], 15))) or "未登录"
        )
    except (OSError, subprocess.SubprocessError):
        account = "查询超时"
    usage: list[str] = []
    try:
        proc = _run(cfg, [agy, "usage"], 15)
        if proc.returncode == 0:
            for line in (proc.stdout or "").splitlines():
                parts = [p.strip() for p in line.split("\t") if p.strip()]
                if len(parts) >= 3:
                    usage.append(f"{parts[0]} · {parts[1]}：{parts[2]}")
    except (OSError, subprocess.SubprocessError):
        pass
    return {"installed": True, "cli": agy, "account": account[:300], "usage": usage[:6]}


# ---------------------------------------------------------------------------
# Saved conversations (agy keeps them; aliases, notes and pins are ours)
# ---------------------------------------------------------------------------


def _meta_path() -> Path:
    from civ_mcp.sources.paths import get_data_dir

    return get_data_dir() / "session_meta.json"


def load_conversation_meta() -> dict[str, dict[str, Any]]:
    path = _meta_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return (
        {str(k): v for k, v in raw.items() if isinstance(v, dict)}
        if isinstance(raw, dict)
        else {}
    )


def _write_meta(meta: dict[str, dict[str, Any]]) -> None:
    path = _meta_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def save_conversation_meta(
    conv_id: str,
    *,
    alias: str | None = None,
    note: str | None = None,
    match_id: str | None = None,
    pinned: bool | None = None,
) -> dict[str, Any]:
    conv_id = _checked(conv_id, "会话", SAFE_CONV_ID_RE)
    meta = load_conversation_meta()
    entry = dict(meta.get(conv_id, {}))
    for key, value in (("alias", alias), ("note", note), ("match_id", match_id)):
        if value is not None:
            entry[key] = str(value).strip()[:200]
    if pinned is not None:
        entry["pinned"] = bool(pinned)
    entry["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    meta[conv_id] = entry
    _write_meta(meta)
    return entry


def parse_conversations(
    stdout: str, meta: dict[str, dict[str, Any]] | None = None
) -> dict[str, Any]:
    """``agy conversations list`` output -> {total_count, total_size, conversations}."""
    meta = meta or {}
    total_count = 0
    total_size = "0 B"
    items: list[dict[str, Any]] = []
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        summary = _CONV_SUMMARY_RE.search(line)
        if summary:
            total_count = int(summary.group("count"))
            total_size = summary.group("total").strip()
            continue
        row = _CONV_ROW_RE.match(line)
        if not row:
            continue
        cid = row.group("id")
        m = meta.get(cid, {})
        items.append(
            {
                "id": cid,
                "size": row.group("size").strip(),
                "modified": row.group("modified").strip(),
                "status": row.group("status").strip(),
                "title": row.group("title").strip() or "（无标题）",
                "alias": str(m.get("alias", "") or ""),
                "note": str(m.get("note", "") or ""),
                "match_id": str(m.get("match_id", "") or ""),
                "pinned": bool(m.get("pinned", False)),
            }
        )
    items.sort(
        key=lambda x: 0 if x["pinned"] else 1
    )  # pinned first, agy's order otherwise
    return {
        "total_count": total_count or len(items),
        "total_size": total_size,
        "conversations": items,
    }


def list_conversations(
    cfg: MentorConfig, *, sort: str = "age", limit: int = 0
) -> dict[str, Any]:
    agy = find_agy(cfg)
    if not agy:
        raise RuntimeError("没有找到 agy 命令：先安装 Antigravity")
    argv = [agy, "conversations", "list", "--sort", "size" if sort == "size" else "age"]
    argv += ["--limit", str(max(0, int(limit)))]
    proc = _run(cfg, argv, 20)
    if proc.returncode != 0:
        raise RuntimeError(
            _output(proc)[:300]
            or f"agy conversations list 出错（代码 {proc.returncode}）"
        )
    return parse_conversations(proc.stdout or "", load_conversation_meta())


def compact_conversations(
    cfg: MentorConfig, ids: list[str], *, delete_backups: bool = False
) -> str:
    agy = find_agy(cfg)
    if not agy:
        raise RuntimeError("没有找到 agy 命令")
    argv = [agy, "conversations", "compact", "-y"]
    if delete_backups:
        argv.append("--delete-backups")
    argv += [_checked(i, "会话", SAFE_CONV_ID_RE) for i in ids]
    proc = _run(cfg, argv, 60)
    if proc.returncode != 0:
        raise RuntimeError(_output(proc)[:300] or f"压缩失败（代码 {proc.returncode}）")
    return _output(proc)[:300] or ("已删除压缩前的备份" if delete_backups else "已压缩")


def clean_conversations(
    cfg: MentorConfig,
    ids: list[str],
    *,
    older_than: str = "",
    keep_recent: int = 0,
) -> str:
    """Delete the given conversations, or the ones older than ``older_than`` (7d, 24h, 2w)."""
    agy = find_agy(cfg)
    if not agy:
        raise RuntimeError("没有找到 agy 命令")
    ids = [_checked(i, "会话", SAFE_CONV_ID_RE) for i in ids]
    older_than = older_than.strip()
    if older_than and not _OLDER_THAN_RE.match(older_than):
        raise ValueError(f"时间写法不对：{older_than!r}（例子：7d、24h、2w）")
    if not ids and not older_than and keep_recent <= 0:
        raise ValueError("要指定删除哪些会话，或者清理条件")
    argv = [agy, "conversations", "clean", "-y"]
    if older_than:
        argv += ["--older-than", older_than]
    if keep_recent > 0:
        argv += ["--keep-recent", str(int(keep_recent))]
    proc = _run(cfg, argv + ids, 60)
    if proc.returncode != 0:
        raise RuntimeError(_output(proc)[:300] or f"删除失败（代码 {proc.returncode}）")
    if ids:
        meta = load_conversation_meta()
        if any(i in meta for i in ids):
            _write_meta({k: v for k, v in meta.items() if k not in ids})
    return _output(proc)[:300] or "已删除"
