"""Persistent configuration & CLI integration helpers for the Civ 6 Advisor GUI."""

from __future__ import annotations

import ipaddress
import json
import os
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from civ_mcp.auth import (
    generate_client_id,
    generate_client_secret,
    generate_strong_passcode,
)
from civ_mcp.settings import VALID_LOG_SCOPES
from civ_mcp.sources.paths import get_mods_dir

DEFAULT_SETTINGS_PATH = Path.home() / ".civ6-mcp" / "gui_settings.json"
VALID_EFFORTS = ("", "none", "low", "medium", "high", "xhigh", "max")
VALID_AGY_MODES = ("turbo", "auto", "accept-edits", "plan", "")
VALID_STDIO_MCP_PROFILES = ("readonly", "compact", "full")
VALID_HTTP_MCP_PROFILES = ("compact", "readonly")
VALID_HTTP_TLS_MODES = ("self_signed", "http", "public_https")


def sanitize_local_bind_host(raw: str | None) -> str:
    """Accept only loopback / local IP / ``0.0.0.0`` bind hosts (never public URLs)."""
    val = (raw or "").strip().lower()
    if not val:
        return "127.0.0.1"
    if val in ("127.0.0.1", "localhost", "0.0.0.0", "::1"):
        return val
    try:
        ipaddress.ip_address(val)
        return val
    except ValueError:
        return "127.0.0.1"


def _default_repo_dir() -> str:
    """Resolve the civ6-mcp repository root (parent of src/civ_mcp)."""
    candidate = Path(__file__).resolve().parents[3]
    if (candidate / "pyproject.toml").exists():
        return str(candidate)
    return str(Path.cwd())


@dataclass
class GuiSettings:
    """Persisted GUI window preferences and Advisor/agy launch configuration."""

    always_on_top: bool = True
    opacity: float = 0.96
    width: int = 1040
    height: int = 720
    sidebar_collapsed: bool = False
    font_size: int = 13

    # Advisor / MCP configuration
    read_only: bool = True
    mcp_profile: str = "readonly"  # "readonly" | "compact" | "full"
    log_scope: str = "fair"
    local_player: str = ""
    mcp_server_name: str = "civ6"

    # External Streamable HTTP/HTTPS MCP server (for external Gemini / MCP clients)
    http_mcp_tls_mode: str = "self_signed"  # "self_signed" | "http" | "public_https"
    http_mcp_host: str = "127.0.0.1"
    http_mcp_port: int = 8765
    http_mcp_public_url: str = ""  # Only used when http_mcp_tls_mode == "public_https"
    http_mcp_profile: str = "compact"  # "compact" | "readonly"
    http_mcp_auth: bool = True  # OAuth 2.0 with static Client ID + Client Secret + passcode
    http_mcp_client_id: str = ""
    http_mcp_client_secret: str = ""
    http_mcp_passcode: str = ""
    http_mcp_redirect_hosts: str = ""  # Optional extra comma-separated OAuth redirect hosts
    http_mcp_auto_start: bool = False
    http_mcp_stateless: bool = False

    # Embedded agy CLI launch options
    agy_model: str = ""
    agy_effort: str = ""
    agy_mode: str = "turbo"
    auto_launch_agy: bool = True
    working_dir: str = ""
    data_dir: str = ""

    def __post_init__(self) -> None:
        self.opacity = max(0.40, min(1.0, float(self.opacity)))
        self.width = max(460, min(3840, int(self.width)))
        self.height = max(340, min(2160, int(self.height)))
        self.font_size = max(10, min(24, int(self.font_size)))
        self.log_scope = (
            self.log_scope.strip().lower()
            if self.log_scope and self.log_scope.strip().lower() in VALID_LOG_SCOPES
            else "fair"
        )
        self.agy_effort = (
            self.agy_effort.strip().lower()
            if self.agy_effort and self.agy_effort.strip().lower() in VALID_EFFORTS
            else ""
        )
        raw_mode = "" if self.agy_mode is None else str(self.agy_mode).strip().lower()
        self.agy_mode = raw_mode if raw_mode in VALID_AGY_MODES else "turbo"
        self.local_player = (self.local_player or "").strip()
        self.agy_model = (self.agy_model or "").strip()
        self.mcp_server_name = (self.mcp_server_name or "civ6").strip() or "civ6"
        raw_mp = (self.mcp_profile or "readonly").strip().lower()
        self.mcp_profile = raw_mp if raw_mp in VALID_STDIO_MCP_PROFILES else "readonly"
        if self.mcp_profile == "compact":
            self.read_only = True
        raw_tls = (self.http_mcp_tls_mode or "self_signed").strip().lower()
        self.http_mcp_tls_mode = raw_tls if raw_tls in VALID_HTTP_TLS_MODES else "self_signed"
        self.http_mcp_host = sanitize_local_bind_host(self.http_mcp_host)
        try:
            self.http_mcp_port = max(1024, min(65535, int(self.http_mcp_port)))
        except (TypeError, ValueError):
            self.http_mcp_port = 8765
        pub = (self.http_mcp_public_url or "").strip().rstrip("/")
        if pub and not pub.startswith("https://"):
            pub = f"https://{pub.lstrip('/')}"
        self.http_mcp_public_url = pub
        raw_hp = (self.http_mcp_profile or "compact").strip().lower()
        self.http_mcp_profile = raw_hp if raw_hp in VALID_HTTP_MCP_PROFILES else "compact"
        self.http_mcp_auth = bool(self.http_mcp_auth)
        self.http_mcp_client_id = (self.http_mcp_client_id or "").strip() or generate_client_id()
        self.http_mcp_client_secret = (
            (self.http_mcp_client_secret or "").strip() or generate_client_secret()
        )
        self.http_mcp_passcode = (
            (self.http_mcp_passcode or "").strip() or generate_strong_passcode()
        )
        self.http_mcp_redirect_hosts = (self.http_mcp_redirect_hosts or "").strip()
        self.http_mcp_auto_start = bool(self.http_mcp_auto_start)
        self.http_mcp_stateless = bool(self.http_mcp_stateless)
        self.data_dir = (self.data_dir or "").strip()
        if not self.working_dir or not Path(self.working_dir).exists():
            self.working_dir = _default_repo_dir()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GuiSettings:
        known = {k for k in cls.__dataclass_fields__}
        filtered = {k: v for k, v in data.items() if k in known}
        return cls(**filtered)


def load_settings(path: Path | None = None) -> GuiSettings:
    """Load GUI settings from disk, falling back to defaults cleanly."""
    target = path or DEFAULT_SETTINGS_PATH
    if not target.exists():
        return GuiSettings()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return GuiSettings.from_dict(raw)
    except (OSError, ValueError, TypeError):
        pass
    return GuiSettings()


def save_settings(settings: GuiSettings, path: Path | None = None) -> Path:
    """Atomically write GUI settings to disk."""
    target = path or DEFAULT_SETTINGS_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(settings.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(tmp, target)
    return target


def find_agy_executable() -> str | None:
    """Locate the ``agy`` CLI binary even if not yet refreshed in active PATH."""
    found = shutil.which("agy")
    if found:
        return found
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        candidate = Path(local_app) / "agy" / "bin" / "agy.exe"
        if candidate.exists():
            return str(candidate)
    else:
        for p in (Path.home() / ".local" / "bin" / "agy", Path("/usr/local/bin/agy")):
            if p.exists():
                return str(p)
    return None


def find_uv_executable() -> str:
    """Locate ``uv`` binary, falling back to ``'uv'``."""
    found = shutil.which("uv")
    if found:
        return found
    if sys.platform == "win32":
        py_scripts = Path(sys.executable).parent / "Scripts" / "uv.exe"
        if py_scripts.exists():
            return str(py_scripts)
    return "uv"


def build_augmented_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Return process env with ``agy`` and ``uv`` directories prepended to PATH."""
    env = dict(os.environ if base_env is None else base_env)
    extra_dirs: list[str] = []

    agy = find_agy_executable()
    if agy:
        extra_dirs.append(str(Path(agy).parent))

    uv = shutil.which("uv")
    if uv:
        extra_dirs.append(str(Path(uv).parent))
    elif sys.platform == "win32":
        local_bin = Path.home() / ".local" / "bin"
        if local_bin.exists():
            extra_dirs.append(str(local_bin))

    current_path = env.get("PATH", "")
    path_parts = [p for p in current_path.split(os.pathsep) if p]
    lower_seen = {p.lower() for p in path_parts}
    prepend = [d for d in extra_dirs if d.lower() not in lower_seen]
    if prepend:
        env["PATH"] = os.pathsep.join(prepend + path_parts)

    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("TERM", "xterm-256color")
    env.setdefault("COLORTERM", "truecolor")
    return env


def build_agy_mcp_add_args(settings: GuiSettings, agy_bin: str | None = None) -> list[str]:
    """Construct the ``agy mcp add ...`` command vector matching current settings."""
    exe = agy_bin or find_agy_executable() or "agy"
    cmd: list[str] = [exe, "mcp", "add"]
    if settings.read_only:
        cmd.extend(["--env", "CIV_MCP_READ_ONLY=1"])
    if settings.mcp_profile == "compact":
        cmd.extend(["--env", "CIV_MCP_PROFILE=compact"])
    if settings.log_scope:
        cmd.extend(["--env", f"CIV_MCP_LOG_SCOPE={settings.log_scope}"])
    if settings.local_player:
        cmd.extend(["--env", f"CIV_MCP_LOCAL_PLAYER={settings.local_player}"])
    if settings.data_dir:
        cmd.extend(["--env", f"CIV_MCP_DATA_DIR={settings.data_dir}"])
    cmd.extend(["--env", "PYTHONUTF8=1", "--env", "PYTHONIOENCODING=utf-8"])
    cmd.extend(
        [
            settings.mcp_server_name,
            "--",
            "uv",
            "run",
            "--directory",
            settings.working_dir,
            "civ-mcp",
        ]
    )
    return cmd


def _win_no_window_kwargs() -> dict[str, Any]:
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def sync_agy_mcp_config(settings: GuiSettings) -> tuple[bool, str]:
    """Synchronize Read-Only / Log Scope / Local Player settings into ``agy mcp``."""
    agy = find_agy_executable()
    if not agy:
        return False, "未找到 agy CLI 可执行文件，请先安装 Antigravity CLI。"
    cmd = build_agy_mcp_add_args(settings, agy_bin=agy)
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
        return False, f"执行 agy mcp add 失败: {exc}"
    out = (proc.stdout or proc.stderr or "").strip()
    if proc.returncode != 0:
        return False, out or f"agy mcp add 返回错误码 {proc.returncode}"
    mode_lbl = "严格只读顾问模式" if settings.read_only else "完整控制模式"
    return True, f"已同步到 agy MCP（{settings.mcp_server_name} · {mode_lbl} · scope={settings.log_scope}）"


def fetch_agy_models() -> list[dict[str, str]]:
    """Query available models from ``agy models``."""
    agy = find_agy_executable()
    if not agy:
        return []
    try:
        proc = subprocess.run(
            [agy, "models"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            env=build_augmented_env(),
            **_win_no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    models: list[dict[str, str]] = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line or "\t" not in line:
            continue
        mid, label = line.split("\t", 1)
        models.append({"id": mid.strip(), "label": label.strip()})
    return models


def fetch_agy_account_summary() -> dict[str, Any]:
    """Fetch ``agy login --status`` and ``agy usage`` safely."""
    agy = find_agy_executable()
    if not agy:
        return {"installed": False, "account": "未安装 agy", "usage": []}

    account = "未知"
    usage_lines: list[str] = []
    env = build_augmented_env()
    try:
        p_auth = subprocess.run(
            [agy, "login", "--status"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            env=env,
            **_win_no_window_kwargs(),
        )
        account = (p_auth.stdout or p_auth.stderr or "").strip() or "未登录"
    except (OSError, subprocess.SubprocessError):
        account = "检测超时"

    try:
        p_use = subprocess.run(
            [agy, "usage"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            env=env,
            **_win_no_window_kwargs(),
        )
        if p_use.returncode == 0:
            for ln in (p_use.stdout or "").splitlines():
                parts = [p.strip() for p in ln.split("\t") if p.strip()]
                if len(parts) >= 3:
                    usage_lines.append(f"{parts[0]} · {parts[1]}: {parts[2]}")
    except (OSError, subprocess.SubprocessError):
        pass

    return {"installed": True, "binary": agy, "account": account, "usage": usage_lines}


def install_observer_mod(repo_dir: Path | None = None, mods_dir: Path | None = None) -> tuple[bool, str]:
    """Copy the optional read-only UI Observer Mod into Civ 6's Mods directory."""
    src_root = (repo_dir or Path(_default_repo_dir())) / "mods" / "civ6_mcp_observer"
    if not (src_root / "civ6_mcp_observer.modinfo").exists():
        return False, f"未找到源 Mod 目录: {src_root}"

    target_root = (mods_dir or get_mods_dir()) / "civ6_mcp_observer"
    try:
        target_root.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src_root, target_root, dirs_exist_ok=True)
    except OSError as exc:
        return False, f"复制 Mod 失败: {exc}"
    return True, f"已安装 UI Observer Mod 到 {target_root}（请在游戏“额外内容”中启用）"
