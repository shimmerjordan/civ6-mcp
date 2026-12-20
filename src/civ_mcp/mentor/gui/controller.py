"""Everything the control panel can do, independent of any UI toolkit.

The web server calls :meth:`Controller.action` from its request threads and
streams :class:`EventHub` messages to the page. Slow work (downloads, checks,
tests, agy commands) runs as named background tasks that report progress as
events. The agy terminal streams separately (see :mod:`civ_mcp.mentor.advisor.terminal`).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from civ_mcp.mentor import __version__, winutil
from civ_mcp.mentor.advisor.terminal import TerminalManager
from civ_mcp.mentor.config import (
    AGY_MODES,
    BUILTIN_PROVIDERS,
    EFFORT_STYLES,
    EFFORTS_BY_KIND,
    HTTP_KINDS,
    LOG_SCOPES,
    MCP_PROFILES,
    PROVIDER_KINDS,
    ROLE_NAMES,
    VISION_BY_KIND,
    MentorConfig,
    RoleConfig,
    default_config_path,
    default_tools_dir,
    delete_secret,
    keyring_user,
    load_config,
    merge_settings,
    save_config,
    secret_source,
    set_secret,
)

log = logging.getLogger(__name__)

# Form fields of the settings page: dotted path -> type. Models and the agy
# advisor have pages of their own (save_models, advisor_save).
FIELDS: dict[str, type] = {
    "hotkey.push_to_talk": list,
    "audio.input_device": str,
    "audio.output_device": str,
    "tts.engine": str,
    "tts.fallback": str,
    "tts.edge_voice": str,
    "tts.edge_rate": str,
    "tts.edge_proxy": str,
    "tts.sapi_voice": str,
    "tts.volume": float,
    "vision.on_keypress": bool,
    "game.local_player": str,
    "game.logs_dir": str,
    "coach.turn_briefing": bool,
    "coach.teaching_level": str,
    "coach.max_proactive_per_turn": int,
    "hud.enabled": bool,
    "hud.font_size": int,
    "hud.opacity": float,
    "hud.bottom_margin": int,
    "hud.read_chars_per_s": float,
    "panel.auto_start": bool,
}

ADVISOR_FIELDS: dict[str, type] = {
    "mcp_server_name": str,
    "mcp_profile": str,
    "log_scope": str,
    "agy_mode": str,
    "agy_model": str,
    "agy_effort": str,
    "auto_launch": bool,
    "font_size": int,
}

EDGE_VOICES = [
    ("zh-CN-XiaoxiaoNeural", "晓晓（女声，默认）"),
    ("zh-CN-YunxiNeural", "云希（男声）"),
    ("zh-CN-YunjianNeural", "云健（男声，有力）"),
    ("zh-CN-XiaoyiNeural", "晓伊（女声，活泼）"),
    ("zh-CN-YunyangNeural", "云扬（男声，播音）"),
    ("zh-CN-liaoning-XiaobeiNeural", "晓北（东北话）"),
    ("zh-CN-shaanxi-XiaoniNeural", "晓妮（陕西话）"),
    ("zh-TW-HsiaoChenNeural", "曉臻（台湾）"),
    ("zh-HK-HiuGaaiNeural", "曉佳（粤语）"),
]

HOTKEY_PRESETS = [
    ("ralt, xbutton2", "右 Alt 或 鼠标侧键 2（默认）"),
    ("xbutton1", "鼠标侧键 1"),
    ("xbutton2", "鼠标侧键 2"),
    ("ralt", "右 Alt"),
    ("f8", "F8"),
    ("ctrl+space", "Ctrl + 空格"),
    ("capslock", "Caps Lock"),
]

TEACHING_LEVELS = [
    ("off", "只回答，不讲解"),
    ("light", "偶尔点拨"),
    ("normal", "正常讲解（默认）"),
    ("intense", "多讲原理"),
]

KIND_LABELS = {
    "openai": "OpenAI 官方（Responses 接口）",
    "openai_chat": "OpenAI 兼容接口（Chat Completions）",
    "qodercn": "Qoder CN 命令行",
    "agy": "Antigravity 命令行（agy）",
}
EFFORT_LABELS = {
    "": "模型默认",
    "none": "不思考（最快）",
    "minimal": "极少",
    "low": "低",
    "medium": "中",
    "high": "高",
    "xhigh": "很高",
    "max": "最高",
}
EFFORT_STYLE_LABELS = {
    "": "按接口地址自动判断",
    "reasoning_effort": "reasoning_effort 参数（OpenAI、OpenRouter 等）",
    "enable_thinking": "enable_thinking + thinking_budget（硅基流动、百炼）",
    "thinking_type": "thinking.type（智谱、火山方舟）",
    "none": "不传（DeepSeek、Kimi：换模型来选是否思考）",
}
# Ready-made OpenAI-compatible endpoints. Model lists change often: the panel reads
# them from the endpoint ("读取模型列表") instead of shipping names that go stale.
PROVIDER_PRESETS = [
    {
        "id": "siliconflow",
        "label": "硅基流动",
        "base_url": "https://api.siliconflow.cn/v1",
        "effort_style": "enable_thinking",
    },
    {
        "id": "deepseek",
        "label": "DeepSeek",
        "base_url": "https://api.deepseek.com/v1",
        "effort_style": "none",
        "models": ["deepseek-chat", "deepseek-reasoner"],
    },
    {
        "id": "dashscope",
        "label": "阿里云百炼",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "effort_style": "enable_thinking",
    },
    {
        "id": "ark",
        "label": "火山方舟",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "effort_style": "thinking_type",
    },
    {
        "id": "zhipu",
        "label": "智谱",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "effort_style": "thinking_type",
    },
    {
        "id": "moonshot",
        "label": "Kimi（月之暗面）",
        "base_url": "https://api.moonshot.cn/v1",
        "effort_style": "none",
    },
    {
        "id": "openrouter",
        "label": "OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
        "effort_style": "reasoning_effort",
    },
    {
        "id": "custom",
        "label": "其他 OpenAI 兼容接口",
        "base_url": "",
        "effort_style": "",
    },
]
ROLE_TEXT = {"fast": "快速回答", "strategist": "深度分析", "briefing": "回合提醒"}
SECRET_KINDS = HTTP_KINDS  # the CLIs log in with their own accounts
_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

TASK_LABELS = {
    "checks": "自检",
    "install_mod": "安装 Mod",
    "export_mod": "生成安装包",
    "download_model": "下载识别模型",
    "install_deps": "安装组件",
    "install_qoder": "安装 Qoder",
    "qoder_status": "检查 Qoder 登录",
    "qoder_models": "读取 Qoder 模型",
    "tts_test": "试听",
    "mic_test": "麦克风测试",
    "bench": "延迟测试",
    "briefing_preview": "读取对局数据",
    "sapi_voices": "读取系统语音",
    "list_models": "读取模型列表",
    "test_model": "测试模型",
    "move_tools": "移动工具文件夹",
    "agy_sync": "注册到 agy",
    "agy_status": "读取 agy 账号",
    "agy_models": "读取 agy 模型",
    "conversations": "读取 agy 会话",
    "conv_compact": "压缩会话",
    "conv_clean": "清理会话",
    "matches": "读取对局",
    "match_archive": "归档对局",
    "sources": "检查数据源",
    "storage": "统计存储",
    "storage_export": "导出备份",
    "data_dir": "更换数据文件夹",
}


def _get_path(cfg: MentorConfig, path: str) -> Any:
    head, *rest = path.split(".")
    if head in ("providers", "roles"):
        table = getattr(cfg, head)
        item = table.get(rest[0])
        return getattr(item, rest[1]) if item is not None else None
    return getattr(getattr(cfg, head), rest[0])


def settings_view(cfg: MentorConfig) -> dict[str, Any]:
    return {path: _get_path(cfg, path) for path in FIELDS}


def _coerce(kind: type, value: Any) -> Any:
    if kind is list:
        if isinstance(value, str):
            return [v.strip() for v in value.split(",") if v.strip()]
        return [str(v).strip() for v in (value or []) if str(v).strip()]
    if kind is bool:
        return (
            value
            if isinstance(value, bool)
            else str(value).lower() in ("1", "true", "yes", "on")
        )
    if kind is int:
        return int(float(value))
    if kind is float:
        return float(value)
    return "" if value is None else str(value).strip()


def form_to_changes(values: dict[str, Any]) -> dict[str, Any]:
    """{"tts.engine": "sapi", "hud.font_size": "20"} -> nested changes for merge_settings."""
    changes: dict[str, Any] = {}
    for path, raw in values.items():
        if path not in FIELDS:
            continue
        value = _coerce(FIELDS[path], raw)
        parts = path.split(".")
        node = changes
        for key in parts[:-1]:
            node = node.setdefault(key, {})
        node[parts[-1]] = value
    hotkeys = changes.get("hotkey", {}).get("push_to_talk")
    if hotkeys is not None:
        from civ_mcp.mentor.audio.hotkey import parse_combo

        if not hotkeys:
            raise ValueError("至少要有一个说话键")
        for spec in hotkeys:
            try:
                parse_combo(spec)
            except ValueError:
                raise ValueError(
                    f"认不出按键 {spec!r}（例子：ralt、xbutton2、f8、ctrl+space）"
                ) from None
    return changes


def mask_name(name: str) -> str:
    """ "alice" -> "a***e": enough to recognise your own account, not to read it off a screenshot."""
    name = name.strip()
    if not name:
        return ""
    if len(name) <= 2:
        return name[0] + "*"
    return name[0] + "*" * min(len(name) - 2, 4) + name[-1]


def engine_argv(config_path: Path | None) -> list[str]:
    """Command line that starts the engine: the .exe itself, or pythonw -m civ_mcp.mentor."""
    if getattr(sys, "frozen", False):
        base = [sys.executable]
    else:
        exe = Path(sys.executable)
        pyw = exe.with_name("pythonw.exe")
        base = [str(pyw if pyw.exists() else exe), "-m", "civ_mcp.mentor"]
    if config_path is not None:
        base += ["--config", str(config_path)]
    return base + ["engine"]


# ---------------------------------------------------------------------------
# The models page
# ---------------------------------------------------------------------------


def models_view(cfg: MentorConfig) -> dict[str, Any]:
    """Providers, each stage's chain and the cloud speech recognition, for the models page."""
    providers = []
    for name, p in cfg.providers.items():
        providers.append(
            {
                "name": name,
                "kind": p.kind,
                "label": p.label,
                "base_url": p.base_url,
                "proxy": p.proxy,
                "api_key_env": p.api_key_env,
                "effort_style": p.effort_style,
                "models": list(p.models),
                "extra_body": p.extra_body,
                "headers": p.headers,
                "cli": p.cli,
                "keep_warm": p.keep_warm,
                "builtin": name in BUILTIN_PROVIDERS,
                "secret": secret_source(cfg, name) if p.kind in SECRET_KINDS else None,
            }
        )
    roles: dict[str, Any] = {}
    for name in ROLE_NAMES:
        role = cfg.roles.get(name) or RoleConfig()
        roles[name] = {
            "enabled": role.enabled,
            "service_tier": role.service_tier,
            "chain": [
                {
                    "provider": e.provider,
                    "model": e.model,
                    "effort": cfg.entry_effort(role, e),
                    "vision": cfg.entry_vision(e),
                }
                for e in role.chain
            ],
        }
    stt = cfg.stt
    return {
        "providers": providers,
        "roles": roles,
        "stt": {
            "engine": stt.engine,
            "fallback": stt.fallback,
            "provider": stt.provider,
            "openai_model": stt.openai_model,
        },
    }


def _str_list(value: Any, where: str) -> list[str]:
    if isinstance(value, str):
        value = [v for v in re.split(r"[,\n]", value)]
    if not isinstance(value, list):
        raise ValueError(f"{where} 应该是一组名字")
    out = []
    for v in value:
        text = str(v).strip()
        if len(text) > 200:
            raise ValueError(f"{where} 里有太长的名字")
        if text and text not in out:
            out.append(text)
    return out


def _table(value: Any, where: str, *, strings: bool = False) -> dict[str, Any]:
    if value in (None, ""):
        return {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"{where} 不是合法的 JSON：{exc.msg}（第 {exc.colno} 个字符）"
            ) from None
    if not isinstance(value, dict):
        raise ValueError(f'{where} 要写成 JSON 对象，例如 {{"top_p": 0.8}}')
    if strings:
        return {str(k): str(v) for k, v in value.items()}
    return value


def models_changes(
    cfg: MentorConfig, draft: dict[str, Any]
) -> tuple[MentorConfig, dict[str, str]]:
    """The validated config the models page describes, and the API keys typed into it."""
    tables: dict[str, dict[str, Any]] = {}
    keys: dict[str, str] = {}
    for item in draft.get("providers") or []:
        name = str(item.get("name", "")).strip()
        if not _NAME_RE.match(name):
            raise ValueError(
                f"接口名字 {name!r} 只能用英文字母、数字、- 和 _（最多 32 个）"
            )
        if name in tables:
            raise ValueError(f"接口名字重复了：{name}")
        kind = str(item.get("kind", ""))
        if kind not in PROVIDER_KINDS:
            raise ValueError(f"{name}：接口类型 {kind!r} 不对")
        if name in BUILTIN_PROVIDERS and kind != cfg.providers[name].kind:
            raise ValueError(f"{name} 是内置接口，不能改类型")
        current = cfg.providers.get(name)
        table = (
            dataclasses.asdict(current)
            if current is not None and current.kind == kind
            else {"kind": kind}
        )
        label = cfg.provider_label(name)
        for key in ("label", "base_url", "proxy", "api_key_env", "effort_style", "cli"):
            if key in item:
                table[key] = str(item.get(key) or "").strip()
        if "keep_warm" in item:
            table["keep_warm"] = bool(item["keep_warm"])
        if "models" in item:
            table["models"] = _str_list(item["models"], f"{label} 的模型列表")
        if "extra_body" in item:
            table["extra_body"] = _table(item["extra_body"], f"{label} 的额外参数")
        if "headers" in item:
            table["headers"] = _table(
                item["headers"], f"{label} 的请求头", strings=True
            )
        if table.get("effort_style", "") not in EFFORT_STYLES:
            raise ValueError(f"{label}：思考强度的传法不对")
        base_url = str(table.get("base_url", ""))
        if base_url and not re.match(r"^https?://", base_url):
            raise ValueError(f"{label}：接口地址要以 http:// 或 https:// 开头")
        if kind == "openai_chat" and not base_url:
            raise ValueError(f"{label}：OpenAI 兼容接口要填接口地址")
        tables[name] = table
        key = str(item.get("key") or "").strip()
        if key:
            if kind not in SECRET_KINDS:
                raise ValueError(f"{label} 不用 API key")
            if kind == "openai" and not base_url and not key.startswith("sk-"):
                raise ValueError(
                    "OpenAI 官方的 key 一般以 sk- 开头，请检查是否复制完整"
                )
            keys[name] = key

    kinds = {n: t["kind"] for n, t in tables.items()}
    for n in BUILTIN_PROVIDERS:
        kinds.setdefault(n, cfg.providers[n].kind)
    roles: dict[str, Any] = {}
    for role_name, role in (draft.get("roles") or {}).items():
        if role_name not in ROLE_NAMES:
            continue
        chain = []
        for i, entry in enumerate(role.get("chain") or []):
            provider = str(entry.get("provider", "")).strip()
            where = f"{ROLE_TEXT[role_name]}第 {i + 1} 个模型"
            if provider not in kinds:
                raise ValueError(f"{where}：没有接口 {provider!r}")
            kind = kinds[provider]
            model = str(entry.get("model") or "").strip()
            effort = str(entry.get("effort") or "").strip()
            if kind in HTTP_KINDS and not model:
                raise ValueError(f"{where}：要填模型名")
            if effort not in EFFORTS_BY_KIND[kind]:
                raise ValueError(
                    f"{where}：{KIND_LABELS[kind]} 不支持思考强度 {effort}"
                )
            out: dict[str, Any] = {
                "provider": provider,
                "model": model,
                "effort": effort,
            }
            vision = entry.get("vision")
            if isinstance(vision, bool) and vision != VISION_BY_KIND[kind]:
                out["vision"] = vision
            chain.append(out)
        if role_name == "fast" and not chain:
            raise ValueError("快速回答至少要有一个模型")
        values: dict[str, Any] = {"chain": chain}
        if role_name == "strategist" and "enabled" in role:
            values["enabled"] = bool(role["enabled"])
        if role_name == "fast" and "service_tier" in role:
            values["service_tier"] = "fast" if role["service_tier"] == "fast" else ""
        roles[role_name] = values

    changes: dict[str, Any] = {"roles": roles} if roles else {}
    stt = draft.get("stt")
    if isinstance(stt, dict):
        changes["stt"] = {
            k: str(stt[k] or "").strip()
            for k in ("engine", "fallback", "provider", "openai_model")
            if k in stt
        }
    providers = tables if draft.get("providers") is not None else None
    return merge_settings(cfg, changes, providers=providers), keys


class EventHub:
    """Fan-out of panel events to every open event stream."""

    def __init__(self) -> None:
        self._subs: list[queue.Queue] = []
        self._lock = threading.Lock()

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=5000)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def publish(self, type_: str, **data: Any) -> None:
        msg = {"type": type_, **data}
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(msg)
            except queue.Full:
                pass


class EngineProcess:
    """The ``engine`` child process and its pipes."""

    def __init__(
        self,
        argv: list[str],
        on_event: Callable[[dict], None],
        on_stderr: Callable[[str], None],
        on_exit: Callable[[int], None],
    ):
        self.argv = argv
        self.on_event = on_event
        self.on_stderr = on_stderr
        self.on_exit = on_exit
        self.proc: subprocess.Popen | None = None
        self._send_lock = threading.Lock()
        self._readers: list[threading.Thread] = []

    def start(self) -> None:
        env = dict(os.environ)
        env.update(
            {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
        )
        self.proc = subprocess.Popen(
            self.argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            creationflags=winutil.CREATE_NO_WINDOW if winutil.IS_WINDOWS else 0,
        )
        winutil.assign_to_kill_job(self.proc.pid)  # the engine never outlives the panel
        self._readers = [
            threading.Thread(
                target=self._read_stdout, name="engine-stdout", daemon=True
            ),
            threading.Thread(
                target=self._read_stderr, name="engine-stderr", daemon=True
            ),
        ]
        for t in self._readers:
            t.start()
        threading.Thread(target=self._wait, name="engine-wait", daemon=True).start()

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def send(self, cmd: dict[str, Any]) -> bool:
        if not self.alive or self.proc is None or self.proc.stdin is None:
            return False
        data = (json.dumps(cmd, ensure_ascii=False) + "\n").encode("utf-8")
        with self._send_lock:
            try:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
            except OSError:
                return False
        return True

    def stop(self, timeout: float = 6.0) -> None:
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return
        self.send({"cmd": "stop"})
        try:
            proc.wait(timeout=timeout)
            return
        except subprocess.TimeoutExpired:
            pass
        if (
            winutil.IS_WINDOWS
        ):  # the venv launcher starts the real interpreter as a child: kill the tree
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                creationflags=winutil.CREATE_NO_WINDOW,
            )
        else:
            proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass

    def _read_stdout(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        for raw in self.proc.stdout:
            text = raw.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                self.on_stderr(text)
                continue
            if isinstance(obj, dict):
                self.on_event(obj)

    def _read_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        for raw in self.proc.stderr:
            text = raw.decode("utf-8", errors="replace").rstrip()
            if text:
                self.on_stderr(text)

    def _wait(self) -> None:
        assert self.proc is not None
        code = self.proc.wait()
        for t in self._readers:  # let the last events (fatal, stopped) through first
            t.join(timeout=3.0)
        self.on_exit(code)


class Controller:
    def __init__(
        self,
        config_path: Path | None = None,
        *,
        shots_dir: Path | None = None,
        terminal: TerminalManager | None = None,
    ):
        self.config_path = config_path
        self.config_error = ""
        try:
            self.cfg = load_config(config_path)
        except (
            Exception
        ) as exc:  # a hand-edited mentor.toml with a mistake: open anyway, on defaults
            self.cfg = MentorConfig()
            self.config_error = str(exc)
        self.hub = EventHub()
        self.terminal = terminal or TerminalManager()
        self.engine: EngineProcess | None = None
        self.engine_state = "stopped"  # stopped | starting | running | stopping
        self.engine_ready: dict[str, Any] = {}
        self.engine_status: dict[str, Any] = {}
        self.engine_fatal = ""
        self.engine_settings_stamp = 0.0
        self.settings_stamp = time.time()
        self.transcript: deque[dict[str, Any]] = deque(maxlen=200)
        self.logs: deque[dict[str, Any]] = deque(maxlen=600)
        self.checks: list[dict[str, Any]] = []
        self.checks_at = 0.0
        self.tasks: dict[str, dict[str, Any]] = {}
        self.devices: dict[str, Any] = {"input": [], "output": []}
        self.qoder_model_list: list[str] = []
        self.sapi_voice_list: list[str] = []
        self.agy_model_list: list[tuple[str, str]] = []
        self.last_export: str = ""
        self.shots_dir = shots_dir
        self._expected_fp = ""
        self._lock = threading.RLock()
        self._closing = False
        # A microphone test the engine runs: the task waits here for mic_test_done.
        self._mic_test_waiter: dict[str, Any] | None = None

    @property
    def config_file(self) -> Path:
        return self.config_path or self.cfg.source_path or default_config_path()

    # ------------------------------------------------------------------
    # Life cycle
    # ------------------------------------------------------------------

    def start_background(self) -> None:
        threading.Thread(target=self._load_devices, daemon=True).start()
        threading.Thread(
            target=self._startup, name="panel-startup", daemon=True
        ).start()

    def _startup(self) -> None:
        if self.shots_dir is None and not self.config_error:
            self._move_old_files()
        self.run_task("checks", self._task_checks, online=False)
        # One click: opening the panel starts the mentor (not in the screenshot self-test).
        if (
            self.cfg.panel.auto_start
            and self.shots_dir is None
            and not self.config_error
        ):
            try:
                self.engine_start()
            except OSError as exc:
                self._log("error", f"自动启动失败：{exc}")

    def _move_old_files(self) -> None:
        """Downloads of older versions into the tools folder; the old agy window's settings."""
        from civ_mcp.mentor.advisor import storage
        from civ_mcp.mentor.setup_tasks import migrate_legacy_tools

        try:
            for line in migrate_legacy_tools(self.cfg):
                self._log("info", f"已移到工具文件夹：{line}")
        except Exception as exc:
            self._log("warning", f"移动旧的下载文件失败：{exc}")
        try:
            changes = storage.old_window_settings(
                self.cfg.advisor, self.cfg.game.local_player
            )
            if changes:
                self._save(merge_settings(self.cfg, changes))
                self._log("info", "已沿用旧 agy 顾问窗口的设置（模型、权限、视野）")
            storage.mark_old_window_settings_moved()
        except Exception as exc:
            self._log("warning", f"读取旧 agy 窗口的设置失败：{exc}")

    def shutdown(self) -> None:
        self._closing = True
        self.terminal.stop()
        engine = self.engine
        if engine is not None and engine.alive:
            engine.stop(timeout=4.0)

    # ------------------------------------------------------------------
    # Logging and events
    # ------------------------------------------------------------------

    def _log(self, level: str, text: str, source: str = "panel") -> None:
        entry = {
            "ts": round(time.time(), 3),
            "level": level,
            "text": text,
            "source": source,
        }
        self.logs.append(entry)
        self.hub.publish("log", **entry)

    def toast(self, text: str, level: str = "info") -> None:
        self.hub.publish("toast", text=text, level=level)

    # ------------------------------------------------------------------
    # Engine
    # ------------------------------------------------------------------

    def _set_engine_state(self, state: str) -> None:
        self.engine_state = state
        self.hub.publish(
            "engine",
            state=state,
            pid=self.engine.proc.pid if self.engine and self.engine.proc else None,
            fatal=self.engine_fatal,
            ready=self.engine_ready,
            restart_needed=self.restart_needed,
        )

    @property
    def restart_needed(self) -> bool:
        return (
            self.engine_state == "running"
            and self.settings_stamp > self.engine_settings_stamp
        )

    @property
    def engine_running(self) -> bool:
        return self.engine is not None and self.engine.alive

    def engine_start(self) -> dict[str, Any]:
        with self._lock:
            if self.engine is not None and self.engine.alive:
                return {"already": True}
            if self.tasks.get("move_tools", {}).get("state") == "running":
                raise RuntimeError("正在移动工具文件夹，等它完成再启动")
            self.engine_fatal = ""
            self.engine_ready = {}
            self.engine_status = {}
            self.engine_settings_stamp = time.time()
            argv = engine_argv(self.config_path)
            # Callbacks of an engine that was replaced (restart) must not touch the new one's state.
            engine = EngineProcess(
                argv,
                lambda ev: self._on_engine_event(ev) if self.engine is engine else None,
                lambda line: (
                    self._on_engine_stderr(line) if self.engine is engine else None
                ),
                lambda code: (
                    self._on_engine_exit(code) if self.engine is engine else None
                ),
            )
            self.engine = engine
            try:
                self.engine.start()
            except OSError as exc:
                self.engine = None
                self.engine_fatal = f"启动失败：{exc}"
                self._set_engine_state("stopped")
                raise
            self._set_engine_state("starting")
            self._log("info", "正在启动导师…")
        return {"started": True}

    def engine_stop(self) -> dict[str, Any]:
        engine = self.engine
        if engine is None or not engine.alive:
            return {"already": True}
        self._set_engine_state("stopping")
        threading.Thread(target=engine.stop, daemon=True).start()
        return {"stopping": True}

    def engine_restart(self) -> dict[str, Any]:
        def go() -> None:
            engine = self.engine
            if engine is not None and engine.alive:
                self._set_engine_state("stopping")
                engine.stop()
            for _ in range(50):
                if self.engine_state == "stopped":
                    break
                time.sleep(0.1)
            try:
                self.engine_start()
            except (OSError, RuntimeError) as exc:
                self._log("error", f"重启失败：{exc}")

        threading.Thread(target=go, daemon=True).start()
        return {"restarting": True}

    def _on_engine_event(self, ev: dict[str, Any]) -> None:
        kind = ev.get("type")
        if kind == "ready":
            self.engine_ready = {k: v for k, v in ev.items() if k not in ("type", "ts")}
            for note in self.engine_ready.get("notes") or []:
                self._log("warning", note, "engine")
            self._set_engine_state("running")
            self._log("info", "导师已就绪")
        elif kind == "status":
            self.engine_status = {k: v for k, v in ev.items() if k != "type"}
        elif kind == "devices":  # the engine followed Windows to other sound devices
            info = {k: v for k, v in ev.items() if k not in ("type", "ts", "notes")}
            self.engine_ready = {
                **self.engine_ready,
                "devices": info,
                "mic": bool(info.get("input")),
                "speaker": bool(info.get("output")),
            }
            self._log(
                "info",
                f"已跟随 Windows 换声音设备：麦克风 {info.get('input') or '不可用'}，"
                f"扬声器 {info.get('output') or '不可用'}",
            )
            for note in ev.get("notes") or []:
                self._log("warning", str(note), "engine")
            threading.Thread(target=self._load_devices, daemon=True).start()
        elif kind in ("question", "answer_done", "answer_cancelled", "say", "error"):
            self.transcript.append(ev)
            if kind == "error":
                self._log("error", str(ev.get("text", "")), "engine")
        elif kind == "depth":  # changed by voice, in game or from this panel
            self._remember_depth(str(ev.get("level") or ""))
        elif kind in ("mic_test", "mic_level"):  # the engine's microphone test
            self.hub.publish(kind, **{k: v for k, v in ev.items() if k != "type"})
            return
        elif kind == "mic_test_done":
            waiter = self._mic_test_waiter
            if waiter is not None:
                waiter["result"] = ev
                waiter["done"].set()
            return
        elif kind == "log":
            self._log(str(ev.get("level", "info")), str(ev.get("text", "")), "engine")
            return
        elif kind == "fatal":
            self.engine_fatal = str(ev.get("text", ""))
            self._log("error", self.engine_fatal, "engine")
        self.hub.publish("engine_event", event=ev)

    def _on_engine_stderr(self, line: str) -> None:
        self._log("debug", line, "engine-stderr")

    def _on_engine_exit(self, code: int) -> None:
        waiter = self._mic_test_waiter
        if waiter is not None:
            waiter["result"] = {"ok": False, "error": "导师已停止，测试中断"}
            waiter["done"].set()
        if code not in (0, None) and not self.engine_fatal and not self._closing:
            tail = [
                e["text"]
                for e in list(self.logs)[-8:]
                if e["source"] == "engine-stderr"
            ]
            self.engine_fatal = f"导师意外退出（代码 {code}）" + (
                f"：{tail[-1][:200]}" if tail else ""
            )
            self._log("error", self.engine_fatal)
        elif code in (0, None):
            self._log("info", "导师已停止")
        self._set_engine_state("stopped")

    def engine_command(self, cmd: dict[str, Any]) -> dict[str, Any]:
        engine = self.engine
        if (
            engine is None
            or not engine.alive
            or self.engine_state not in ("running", "starting")
        ):
            raise RuntimeError("导师还没有启动")
        if not engine.send(cmd):
            raise RuntimeError("和导师进程的连接断了")
        return {"sent": True}

    # ------------------------------------------------------------------
    # Tasks
    # ------------------------------------------------------------------

    def run_task(
        self, name: str, fn: Callable[..., Any], **kwargs: Any
    ) -> dict[str, Any]:
        with self._lock:
            current = self.tasks.get(name)
            if current and current.get("state") == "running":
                return {"already": True}
            self.tasks[name] = {
                "state": "running",
                "progress": None,
                "message": "开始……",
                "started": time.time(),
            }
        self.hub.publish("task", name=name, **self.tasks[name])
        last = {"t": 0.0}

        def progress(message: str, fraction: float | None = None) -> None:
            info = self.tasks[name]
            info["message"] = message
            info["progress"] = fraction
            now = time.monotonic()
            if now - last["t"] > 0.25 or fraction in (0.0, 1.0):
                last["t"] = now
                self.hub.publish("task", name=name, **info)

        def runner() -> None:
            try:
                result = fn(progress, **kwargs)
                self.tasks[name] = {
                    "state": "done",
                    "progress": 1.0,
                    "message": "完成",
                    "result": result,
                    "finished": time.time(),
                }
            except Exception as exc:
                log.exception("task %s failed", name)
                self.tasks[name] = {
                    "state": "failed",
                    "progress": None,
                    "message": str(exc)[:500],
                    "finished": time.time(),
                }
                self._log("error", f"{TASK_LABELS.get(name, name)}失败：{exc}")
            self.hub.publish("task", name=name, **self.tasks[name])
            if name != "checks":
                self.hub.publish("state_changed")

        threading.Thread(target=runner, name=f"task-{name}", daemon=True).start()
        return {"started": True}

    # -- individual tasks --------------------------------------------------

    def _task_checks(
        self, progress: Callable, online: bool = False
    ) -> list[dict[str, Any]]:
        from civ_mcp.mentor.checks import run_checks

        progress("正在检查……", None)
        checks = [c.to_dict() for c in run_checks(self.cfg, online=online)]
        self.checks = checks
        self.checks_at = time.time()
        self.hub.publish("checks", checks=checks, at=self.checks_at)
        return checks

    def _task_install_mod(self, progress: Callable) -> dict[str, Any]:
        from civ_mcp.mentor.game import observer_mod as om
        from civ_mcp.sources.paths import get_mods_dir

        progress("生成并检查 Mod（只读检查）……", 0.2)
        dest = om.install_fresh(get_mods_dir())
        fp = om.installed_fingerprint(dest)
        self._log("info", f"观察 Mod 已安装到 {dest}（指纹 {fp}）")
        self._refresh_checks_soon()
        return {"path": str(dest), "fingerprint": fp}

    def _task_export_mod(self, progress: Callable) -> dict[str, Any]:
        from civ_mcp.mentor.game import observer_mod as om

        progress("打包……", 0.3)
        zip_path, fp = om.export_package(self.cfg.data_dir / "exports")
        self.last_export = str(zip_path)
        self._log("info", f"已生成给朋友的安装包：{zip_path}")
        try:
            winutil.open_path(zip_path, select=True)
        except OSError:
            pass
        return {"path": str(zip_path), "fingerprint": fp}

    def _task_download_model(
        self, progress: Callable, mirror: str = "", proxy: str = "", force: bool = False
    ) -> dict[str, Any]:
        from civ_mcp.mentor.setup_tasks import download_sensevoice
        from civ_mcp.mentor.stt.sensevoice import SenseVoiceSTT

        target = download_sensevoice(
            self.cfg, mirror=mirror, proxy=proxy, force=force, progress=progress
        )
        progress("加载模型试一下……", None)
        t0 = time.perf_counter()
        SenseVoiceSTT(
            target, num_threads=self.cfg.stt.num_threads, language=self.cfg.stt.language
        ).warmup()
        self._refresh_checks_soon()
        return {"path": str(target), "load_s": round(time.perf_counter() - t0, 1)}

    def _task_install_deps(self, progress: Callable) -> dict[str, Any]:
        """``uv sync`` the voice packages into this source folder's .venv."""
        from civ_mcp.mentor import deps

        still_missing = deps.install(progress)
        self._load_devices()
        self._refresh_checks_soon()
        if still_missing:
            raise RuntimeError("装完仍然缺少：" + "、".join(still_missing))
        if self.engine_running:
            self.settings_stamp = time.time()  # shows "restart the mentor" in the panel
            self._log("info", "组件已装好；重启导师后生效")
        else:
            self._log("info", "组件已装好")
        return {"installed": True}

    def _open_sound_settings(self) -> dict[str, Any]:
        winutil.open_sound_settings()
        return {"opened": True}

    def _task_install_qoder(
        self, progress: Callable, proxy: str = ""
    ) -> dict[str, Any]:
        from civ_mcp.mentor.setup_tasks import install_qoder_cli

        path, version = install_qoder_cli(self.cfg, proxy=proxy, progress=progress)
        self._refresh_checks_soon()
        return {"path": str(path), "version": version}

    def _qoder_exe(self, cfg: MentorConfig | None = None) -> str:
        from civ_mcp.mentor.llm.cli_backend import resolve_qoder_cli

        cfg = cfg or self.cfg
        provider = cfg.providers.get("qodercn")
        exe, reason = resolve_qoder_cli(
            provider.cli if provider else "",
            [cfg.qoder_dir, cfg.legacy_tool_dirs["qoder"]],
        )
        if exe is None:
            raise RuntimeError(reason)
        return exe

    def _task_qoder_status(self, progress: Callable) -> dict[str, Any]:
        from civ_mcp.mentor.setup_tasks import qoder_status

        progress("正在询问 Qoder（大约 15 秒）……", None)
        data = qoder_status(
            self._qoder_exe(), self.cfg.data_dir / "cli-workdir" / "qodercn"
        )
        user = data.get("username") or data.get("Username") or data.get("user") or ""
        if isinstance(user, dict):
            user = user.get("name") or user.get("username") or ""
        logged_in = bool(user) or bool(data.get("email") or data.get("Email"))
        # Shown masked: the panel may end up in a screenshot someone shares.
        return {
            "logged_in": logged_in,
            "user": mask_name(str(user)),
            "user_type": str(data.get("userType") or data.get("user_type") or ""),
        }

    def _task_qoder_models(self, progress: Callable) -> list[str]:
        from civ_mcp.mentor.setup_tasks import qoder_models

        progress("读取模型列表（大约 15 秒）……", None)
        models = qoder_models(
            self._qoder_exe(), self.cfg.data_dir / "cli-workdir" / "qodercn"
        )
        self.qoder_model_list = models
        return models

    def _task_tts_test(self, progress: Callable, text: str = "") -> dict[str, Any]:
        from civ_mcp.mentor import app, deps
        from civ_mcp.mentor.audio import devices
        from civ_mcp.mentor.audio.player import AudioPlayer

        notes: list[str] = []
        tts = app.build_tts(self.cfg, notes)
        if tts is None:
            raise RuntimeError("；".join(notes) or "没有可用的语音合成")
        text = text.strip() or "你好，我是你的文明6导师。按住说话键就能问我。"
        progress("合成中……", None)
        t0 = time.perf_counter()
        pcm = asyncio.run(tts.synthesize(text))
        synth_s = time.perf_counter() - t0
        try:
            with devices.PORTAUDIO_LOCK:
                devices.sync_portaudio()  # Windows' default may have changed since
                device, note = devices.pick_device(
                    self.cfg.audio.output_device, "output"
                )
                if note:
                    self._log("warning", note)
                name = devices.device_name(device, "output")
                player = AudioPlayer(device=device, volume=self.cfg.tts.volume)
                player.start()
                try:
                    progress(f"播放中（{name}）……" if name else "播放中……", None)
                    player.enqueue(pcm)
                    asyncio.run(player.wait_idle())
                    time.sleep(0.2)
                finally:
                    player.close()
        except ModuleNotFoundError as exc:
            raise RuntimeError(deps.explain(exc)) from exc
        return {
            "engine": tts.last_engine,
            "device": name,
            "synth_s": round(synth_s, 2),
            "audio_s": round(len(pcm) / 48000, 1),
        }

    def _task_mic_test(
        self, progress: Callable, seconds: float = 4.0
    ) -> dict[str, Any]:
        """Say a sentence and see whether the mentor hears and understands it.

        With the mentor running, its own microphone, voice detector and local
        recogniser do the test (the talk key's own path); otherwise this
        process records from the microphone the mentor would use. The level
        goes out live as ``mic_level`` events. Only local recognisers are
        used and nothing is saved: the recording never leaves this PC.
        """
        seconds = max(1.0, min(8.0, float(seconds)))
        if self.engine_running and self.engine_state == "running":
            return self._mic_test_in_engine(progress, seconds)
        return self._mic_test_here(progress, seconds)

    def _mic_test_in_engine(self, progress: Callable, seconds: float) -> dict[str, Any]:
        waiter: dict[str, Any] = {"done": threading.Event(), "result": None}
        self._mic_test_waiter = waiter
        try:
            self.engine_command({"cmd": "mic_test", "seconds": seconds})
            progress("请说一句话……", None)
            if not waiter["done"].wait(seconds + 60):
                raise RuntimeError("导师没有回应这次测试")
        finally:
            self._mic_test_waiter = None
        result = {
            k: v for k, v in (waiter["result"] or {}).items() if k not in ("type", "ts")
        }
        if not result.get("ok"):
            raise RuntimeError(str(result.get("error") or "麦克风测试失败"))
        return result

    def _mic_test_here(self, progress: Callable, seconds: float) -> dict[str, Any]:
        from civ_mcp.mentor import deps

        try:
            import sounddevice  # noqa: F401
        except ModuleNotFoundError as exc:
            raise RuntimeError(deps.explain(exc)) from exc

        from civ_mcp.mentor.audio import devices
        from civ_mcp.mentor.audio.mic import (
            SAMPLE_RATE,
            MicRecorder,
            db,
            duration_ms,
            mic_test_verdict,
        )

        with devices.PORTAUDIO_LOCK:
            devices.sync_portaudio()  # Windows' default may have changed since
            device, note = devices.pick_device(self.cfg.audio.input_device, "input")
            if note:
                self._log("warning", note)
            name = devices.device_name(device, "input")
            mic = MicRecorder(device=device)
            try:
                mic.start()
                time.sleep(0.5)  # learn the background level before the test starts
                noise, threshold = mic.noise_floor, mic.threshold
                mic.begin_segment()
                self.hub.publish(
                    "mic_test",
                    phase="recording",
                    seconds=seconds,
                    device=name,
                    threshold_db=db(threshold),
                    noise_db=db(noise),
                )
                progress(
                    f"正在用“{name}”录音，请说一句话……"
                    if name
                    else "正在录音，请说一句话……",
                    None,
                )
                end = time.monotonic() + seconds
                while (left := end - time.monotonic()) > 0:
                    self.hub.publish(
                        "mic_level",
                        db=db(mic.level),
                        voiced=mic.voiced,
                        left=round(left, 1),
                    )
                    time.sleep(min(0.1, left))
                pcm = mic.end_segment()
            finally:
                mic.close()
        result: dict[str, Any] = {
            "ok": True,
            "source": "panel",
            "device": name,
            "seconds": round(duration_ms(pcm, SAMPLE_RATE) / 1000, 1),
            "peak_db": db(mic.peak),
            "noise_db": db(noise),
            "threshold_db": db(threshold),
            "voiced": mic.voiced,
            "silent": mic.silent,
            "text": None,
            "stt": "",
        }
        from civ_mcp.mentor.stt.sensevoice import SenseVoiceSTT

        stt = SenseVoiceSTT(
            self.cfg.sensevoice_dir,
            num_threads=self.cfg.stt.num_threads,
            language=self.cfg.stt.language,
        )
        if not result["silent"] and stt.available() and deps.has_module("sherpa_onnx"):
            progress("识别中……", None)
            self.hub.publish("mic_test", phase="recognizing")
            try:
                result["text"] = stt.transcribe_sync(pcm, SAMPLE_RATE).strip()
                result["stt"] = stt.name
            except Exception as exc:  # the level test still stands
                self._log("warning", f"麦克风测试：本地识别出错：{exc}")
                result["stt_error"] = str(exc)[:200]
        result.update(mic_test_verdict(result))
        return result

    def _task_bench(self, progress: Callable) -> dict[str, Any]:
        from civ_mcp.mentor import app
        from civ_mcp.mentor.brain.prompts import system_prompt
        from civ_mcp.mentor.llm.base import ChatMessage

        notes: list[str] = []
        out: dict[str, Any] = {}
        tts = app.build_tts(self.cfg, notes)

        async def go() -> None:
            if tts is not None:
                times = []
                for i in range(3):
                    progress(f"语音合成第 {i + 1} 次……", i / 6)
                    t0 = time.perf_counter()
                    await tts.synthesize("先把学院建在山脚下，下回合就能拿到尤里卡。")
                    times.append(round((time.perf_counter() - t0) * 1000))
                out["tts"] = {"engine": tts.last_engine, "ms": times}
            routers = app.build_routers(self.cfg, {}, notes)
            fast = routers.get("fast")
            try:
                if fast is not None and fast.backends:
                    progress(f"快速模型（{fast.describe()[0]}）……", 0.6)
                    req = fast.request(
                        system_prompt("fast", "light"),
                        [
                            ChatMessage(
                                "user",
                                "文明6里学院区域的相邻加成来自哪些地形？一句话回答。",
                            )
                        ],
                    )
                    t0 = time.perf_counter()
                    first = None
                    async for _ in fast.stream(req):
                        if first is None:
                            first = round((time.perf_counter() - t0) * 1000)
                    out["fast"] = {
                        "backend": fast.last_backend,
                        "first_token_ms": first,
                        "total_ms": round((time.perf_counter() - t0) * 1000),
                    }
            finally:
                for router in {
                    id(r): r for r in routers.values() if r is not None
                }.values():
                    await router.aclose()

        asyncio.run(go())
        out["notes"] = notes
        return out

    def _task_briefing_preview(self, progress: Callable) -> str:
        from civ_mcp.mentor import app
        from civ_mcp.mentor.cli import _prime_store

        progress("读取游戏日志……", None)
        mentor = app.build_mentor(self.cfg, audio=False, hud=False)

        async def go() -> str:
            await _prime_store(mentor)
            text = await mentor.briefing.build(
                max_chars=self.cfg.coach.briefing_max_chars
            )
            return mentor.store.status_line() + "\n\n" + (text or "（还没有对局数据）")

        return asyncio.run(go())

    def _task_sapi_voices(self, progress: Callable) -> list[str]:
        from civ_mcp.mentor.tts.sapi import SapiTTS

        voices = SapiTTS("").list_voices()
        self.sapi_voice_list = voices
        return voices

    def _refresh_checks_soon(self) -> None:
        threading.Timer(
            0.5, lambda: self.run_task("checks", self._task_checks, online=False)
        ).start()

    def _load_devices(self) -> None:
        """The device lists for the settings page, and Windows' default devices now."""
        from civ_mcp.mentor import deps
        from civ_mcp.mentor.audio import devices as dev

        try:
            with dev.PORTAUDIO_LOCK:
                dev.sync_portaudio()  # PortAudio's list is from when it started
                found = dev.list_devices()
                defaults = {
                    kind: dev.device_name(None, kind) for kind in ("input", "output")
                }
            first_api = (
                found[0]["hostapi"] if found else ""
            )  # MME: the names resolve_device matches first
            pick = [d for d in found if d["hostapi"] == first_api] or found
            self.devices = {
                "input": list(
                    dict.fromkeys(d["name"] for d in pick if d["inputs"] > 0)
                ),
                "output": list(
                    dict.fromkeys(d["name"] for d in pick if d["outputs"] > 0)
                ),
                "default_input": defaults["input"],
                "default_output": defaults["output"],
            }
        except Exception as exc:
            self.devices = {"input": [], "output": [], "error": deps.explain(exc)}
            self._log("warning", f"读取声音设备失败：{deps.explain(exc)}")

    # ------------------------------------------------------------------
    # Settings and secrets
    # ------------------------------------------------------------------

    def _save(self, new_cfg: MentorConfig, *, engine_affected: bool = True) -> Path:
        path = save_config(new_cfg, self.config_file)
        new_cfg.source_path = path
        self.cfg = new_cfg
        self.config_error = ""
        if engine_affected:
            self.settings_stamp = time.time()
        self.hub.publish("state_changed")
        return path

    def save_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        changes = form_to_changes(values)
        path = self._save(merge_settings(self.cfg, changes))
        self._log("info", f"设置已保存到 {path}")
        self._refresh_checks_soon()
        return {"path": str(path), "restart_needed": self.restart_needed}

    def reset_settings(self) -> dict[str, Any]:
        path = self.config_file
        if path.exists():
            backup = path.with_name(path.name + ".bak")
            path.replace(backup)
            self._log("info", f"已恢复默认设置（原文件备份为 {backup.name}）")
        self.cfg = load_config(self.config_path)
        self.config_error = ""
        self.settings_stamp = time.time()
        self._refresh_checks_soon()
        self.hub.publish("state_changed")
        return {"restart_needed": self.restart_needed}

    def _secret_provider(self, provider: str) -> Any:
        p = self.cfg.providers.get(provider)
        if p is None or p.kind not in SECRET_KINDS:
            raise ValueError(f"不支持的密钥：{provider}")
        return p

    def set_secret(self, provider: str, value: str) -> dict[str, Any]:
        p = self._secret_provider(provider)
        value = value.strip()
        if not value:
            raise ValueError("没有输入内容")
        if p.kind == "openai" and not p.base_url and not value.startswith("sk-"):
            raise ValueError("OpenAI key 一般以 sk- 开头，请检查是否复制完整")
        set_secret(provider, value, keyring_user(self.cfg, provider))
        self.settings_stamp = time.time()
        self._log(
            "info",
            f"{self.cfg.provider_label(provider)} 的密钥已保存到 Windows 凭据管理器",
        )
        self._refresh_checks_soon()
        self.hub.publish("state_changed")
        return {"restart_needed": self.restart_needed}

    def delete_secret(self, provider: str) -> dict[str, Any]:
        self._secret_provider(provider)
        removed = delete_secret(provider, keyring_user(self.cfg, provider))
        self.settings_stamp = time.time()
        self._refresh_checks_soon()
        self.hub.publish("state_changed")
        return {"removed": removed, "restart_needed": self.restart_needed}

    def save_models(self, draft: dict[str, Any]) -> dict[str, Any]:
        new_cfg, keys = models_changes(self.cfg, draft)
        for name, key in keys.items():
            set_secret(name, key, keyring_user(new_cfg, name))
        removed = [n for n in self.cfg.providers if n not in new_cfg.providers]
        users_left = {keyring_user(new_cfg, n) for n in new_cfg.providers}
        for name in removed:
            user = keyring_user(self.cfg, name)
            if user not in users_left:
                try:
                    delete_secret(name, user)
                except Exception:
                    pass
        path = self._save(new_cfg)
        self._log("info", f"模型设置已保存到 {path}")
        self._refresh_checks_soon()
        return {"path": str(path), "restart_needed": self.restart_needed}

    def _draft(self, body: dict[str, Any]) -> tuple[MentorConfig, dict[str, str]]:
        draft = body.get("draft")
        if not isinstance(draft, dict):
            return self.cfg, {}
        return models_changes(self.cfg, draft)

    def _task_list_models(
        self, progress: Callable, cfg: MentorConfig, keys: dict[str, str], provider: str
    ) -> dict[str, Any]:
        from civ_mcp.mentor.advisor import agy
        from civ_mcp.mentor.setup_tasks import list_http_models, qoder_models

        p = cfg.providers.get(provider)
        if p is None:
            raise ValueError(f"没有这个接口：{provider}")
        progress(f"正在读取 {cfg.provider_label(provider)} 的模型……", None)
        if p.kind in HTTP_KINDS:
            names = list_http_models(cfg, provider, api_key=keys.get(provider, ""))
        elif p.kind == "qodercn":
            names = qoder_models(
                self._qoder_exe(cfg), cfg.data_dir / "cli-workdir" / "qodercn"
            )
            self.qoder_model_list = names
        else:
            pairs = agy.list_models(cfg)
            self.agy_model_list = pairs
            names = [model_id for model_id, _ in pairs]
        return {"provider": provider, "models": names}

    def _task_test_model(
        self,
        progress: Callable,
        cfg: MentorConfig,
        keys: dict[str, str],
        provider: str,
        model: str,
        effort: str,
        row: str,
    ) -> dict[str, Any]:
        from civ_mcp.mentor.setup_tasks import test_model

        result = test_model(
            cfg, provider, model, effort, progress, api_key=keys.get(provider, "")
        )
        return {**result, "row": row}

    def window_prefs(self, body: dict[str, Any]) -> dict[str, Any]:
        """Pin the panel window and set its opacity; ``preview`` applies without saving (a slider being dragged)."""
        panel: dict[str, Any] = {}
        if "always_on_top" in body:
            panel["always_on_top"] = bool(body["always_on_top"])
        if "opacity" in body:
            panel["opacity"] = round(max(0.3, min(1.0, float(body["opacity"]))), 2)
        if body.get("preview"):
            current = {**dataclasses.asdict(self.cfg.panel), **panel}
            applied = self.apply_window_prefs(
                current["always_on_top"], current["opacity"]
            )
            return {"applied": applied, **current}
        if panel:
            self._save(
                merge_settings(self.cfg, {"panel": panel}), engine_affected=False
            )
        applied = self.apply_window_prefs()
        return {"applied": applied, **dataclasses.asdict(self.cfg.panel)}

    def apply_window_prefs(
        self, always_on_top: bool | None = None, opacity: float | None = None
    ) -> bool:
        from civ_mcp.mentor.gui.app import WINDOW_TITLE

        try:
            return winutil.set_window_prefs(
                WINDOW_TITLE,
                always_on_top=self.cfg.panel.always_on_top
                if always_on_top is None
                else always_on_top,
                opacity=self.cfg.panel.opacity if opacity is None else opacity,
            )
        except Exception as exc:
            log.debug("window prefs failed: %s", exc)
            return False

    # ------------------------------------------------------------------
    # Tools folder
    # ------------------------------------------------------------------

    def tools_state(self) -> dict[str, Any]:
        from civ_mcp.mentor.setup_tasks import tools_summary

        summary = tools_summary(self.cfg)
        return {
            **summary,
            "default": str(default_tools_dir()),
            "custom": bool(self.cfg.tools.dir.strip()),
        }

    def set_tools_dir(self, new_dir: str) -> dict[str, Any]:
        if self.engine_running:
            raise RuntimeError("导师正在用这些文件：先停止导师再移动")
        raw = new_dir.strip().strip('"')
        target = Path(raw).expanduser() if raw else default_tools_dir()
        if not target.is_absolute():
            raise ValueError("要写完整路径，例如 D:\\CivMentor\\tools")
        return self.run_task("move_tools", self._task_move_tools, target=target)

    def _task_move_tools(self, progress: Callable, target: Path) -> dict[str, Any]:
        from civ_mcp.mentor.setup_tasks import move_tools

        old = self.cfg.tools_dir
        moved = move_tools(old, target, progress)
        same_as_default = os.path.normcase(str(target.resolve())) == os.path.normcase(
            str(default_tools_dir().resolve())
        )
        self._save(
            merge_settings(
                self.cfg, {"tools": {"dir": "" if same_as_default else str(target)}}
            )
        )
        self._log(
            "info",
            f"工具文件夹改为 {target}"
            + (f"（已移动：{'、'.join(moved)}）" if moved else ""),
        )
        self._refresh_checks_soon()
        return {"dir": str(target), "moved": moved}

    def pick_folder(self, which: str, start: str = "") -> dict[str, Any]:
        from civ_mcp.mentor.gui.app import WINDOW_TITLE

        prompts = {
            "tools": "选择工具文件夹（语音识别模型和 Qoder 命令行放在这里）",
            "data": "选择数据文件夹（对局归档、截图、导师设置放在这里）",
            "logs": "选择游戏日志文件夹",
        }
        if which not in prompts:
            raise ValueError(f"unknown folder {which!r}")
        path = winutil.pick_folder(WINDOW_TITLE, prompts[which], start)
        return {"path": path or "", "cancelled": path is None}

    # ------------------------------------------------------------------
    # The agy advisor
    # ------------------------------------------------------------------

    def advisor_state(self) -> dict[str, Any]:
        from civ_mcp.mentor.advisor import agy

        exe = agy.find_agy(self.cfg)
        return {
            "settings": dataclasses.asdict(self.cfg.advisor),
            "cli": exe,
            "terminal": dict(self.terminal.info),
            "mcp_command": agy.mcp_server_command(self.cfg.advisor.mcp_profile),
            "models": self.agy_model_list,
        }

    def advisor_save(
        self, values: dict[str, Any], *, sync: bool = False
    ) -> dict[str, Any]:
        changes: dict[str, Any] = {}
        for key, kind in ADVISOR_FIELDS.items():
            if key in values:
                changes[key] = _coerce(kind, values[key])
        if changes.get("mcp_profile", self.cfg.advisor.mcp_profile) not in MCP_PROFILES:
            raise ValueError("工具档位不对")
        if changes.get("log_scope", self.cfg.advisor.log_scope) not in LOG_SCOPES:
            raise ValueError("视野不对")
        if changes.get("agy_mode", self.cfg.advisor.agy_mode) not in AGY_MODES:
            raise ValueError("权限模式不对")
        model = changes.get("agy_model", "")
        if model and not re.match(r"^[A-Za-z0-9._:/@+-]{1,128}$", model):
            raise ValueError(f"模型名 {model!r} 含有不允许的字符")
        if "font_size" in changes:
            changes["font_size"] = max(10, min(24, changes["font_size"]))
        new = {"advisor": changes}
        if "local_player" in values:
            new["game"] = {"local_player": _coerce(str, values["local_player"])}
        self._save(merge_settings(self.cfg, new), engine_affected="game" in new)
        if sync:
            self.run_task("agy_sync", self._task_agy_sync)
        return {"settings": dataclasses.asdict(self.cfg.advisor)}

    def _task_agy_sync(self, progress: Callable) -> str:
        from civ_mcp.mentor.advisor import agy

        progress("正在注册 civ6-mcp……", None)
        message = agy.sync_mcp(self.cfg)
        self._write_sync_mark()
        self._log("info", message)
        return message

    def _sync_mark(self) -> Path:
        return self.cfg.data_dir / "agy-workdir" / ".civ6-mcp-registered.json"

    def _sync_signature(self) -> str:
        from civ_mcp.mentor.advisor import agy

        exe = agy.find_agy(self.cfg) or ""
        return json.dumps(agy.build_mcp_add_args(self.cfg, exe)[1:], ensure_ascii=False)

    def _write_sync_mark(self) -> None:
        try:
            mark = self._sync_mark()
            mark.parent.mkdir(parents=True, exist_ok=True)
            mark.write_text(self._sync_signature(), encoding="utf-8")
        except OSError:
            pass

    def _needs_sync(self) -> bool:
        try:
            return (
                self._sync_mark().read_text(encoding="utf-8") != self._sync_signature()
            )
        except OSError:
            return True

    def term_start(
        self, mode: str = "agy", resume_id: str = "", cols: int = 100, rows: int = 30
    ) -> dict[str, Any]:
        from civ_mcp.mentor.advisor import agy

        start_agy = mode == "agy" or bool(resume_id)
        exe = agy.find_agy(self.cfg)
        if start_agy and not exe:
            raise RuntimeError("没有找到 agy 命令：先安装 Antigravity（组件页）")
        argv = agy.terminal_argv(
            self.cfg, start_agy=start_agy, resume_id=resume_id or None, agy=exe
        )
        if start_agy and self._needs_sync():
            try:  # agy reads the game through civ6-mcp: register it before the first start
                self._log("info", agy.sync_mcp(self.cfg))
                self._write_sync_mark()
            except Exception as exc:
                self._log("warning", f"注册 civ6-mcp 失败（agy 照常启动）：{exc}")
        gen = self.terminal.start(
            argv,
            cwd=agy.agy_workdir(self.cfg),
            env=agy.augmented_env(exe),
            cols=cols,
            rows=rows,
            mode="agy" if start_agy else "shell",
            resume_id=resume_id,
        )
        return {"gen": gen}

    def term_input(self, data: str) -> dict[str, Any]:
        if not self.terminal.write(data[:20000]):
            raise RuntimeError("终端没有在运行")
        return {}

    def _task_agy_status(self, progress: Callable) -> dict[str, Any]:
        from civ_mcp.mentor.advisor import agy

        progress("正在询问 agy……", None)
        return agy.account_summary(self.cfg)

    def _task_agy_models(self, progress: Callable) -> list[tuple[str, str]]:
        from civ_mcp.mentor.advisor import agy

        progress("正在读取 agy 的模型……", None)
        self.agy_model_list = agy.list_models(self.cfg)
        return self.agy_model_list

    def _task_conversations(
        self, progress: Callable, sort: str = "age"
    ) -> dict[str, Any]:
        from civ_mcp.mentor.advisor import agy

        progress("正在读取 agy 的会话……", None)
        return agy.list_conversations(self.cfg, sort=sort)

    def _task_conv_compact(
        self, progress: Callable, ids: list[str], delete_backups: bool
    ) -> str:
        from civ_mcp.mentor.advisor import agy

        progress("正在压缩……", None)
        return agy.compact_conversations(self.cfg, ids, delete_backups=delete_backups)

    def _task_conv_clean(
        self, progress: Callable, ids: list[str], older_than: str, keep_recent: int
    ) -> str:
        from civ_mcp.mentor.advisor import agy

        progress("正在删除……", None)
        return agy.clean_conversations(
            self.cfg, ids, older_than=older_than, keep_recent=keep_recent
        )

    # -- matches, sources, storage -------------------------------------------

    def _live_logs(self) -> Path:
        from civ_mcp.mentor import app

        return app.logs_dir(self.cfg)

    def _task_matches(self, progress: Callable) -> dict[str, Any]:
        from civ_mcp.mentor.advisor import matches

        progress("正在读取对局和存档……", None)
        return matches.matches_view(
            self._live_logs(), player_hint=self.cfg.game.local_player
        )

    def _task_match_archive(self, progress: Callable, name: str) -> dict[str, Any]:
        from civ_mcp.mentor.advisor import matches

        progress("正在复制游戏日志……", None)
        result = matches.archive(self._live_logs(), name)
        self._log("info", result["message"])
        return result

    def _task_sources(self, progress: Callable) -> dict[str, Any]:
        from civ_mcp.mentor.advisor import matches

        progress("正在检查五个数据源……", None)
        return matches.sources_status(
            self._live_logs(), player_hint=self.cfg.game.local_player
        )

    def _task_storage(self, progress: Callable) -> dict[str, Any]:
        from civ_mcp.mentor.advisor import storage

        progress("正在统计……", None)
        return storage.storage_overview()

    def _task_storage_export(self, progress: Callable) -> dict[str, Any]:
        from civ_mcp.mentor.advisor import storage

        progress("正在打包……", None)
        path = storage.export_backup()
        self._log("info", f"已导出备份：{path}")
        try:
            winutil.open_path(path, select=True)
        except OSError:
            pass
        return {"path": str(path)}

    def _task_data_dir(self, progress: Callable, new_dir: str) -> dict[str, Any]:
        from civ_mcp.mentor.advisor import storage

        progress("正在复制数据……", None)
        target, copied = storage.change_data_dir(new_dir)
        self._log(
            "info",
            f"数据文件夹改为 {target}（复制了 {copied} 项，原文件夹没有删除）。重新打开控制面板后生效。",
        )
        return {"dir": str(target), "copied": copied}

    # ------------------------------------------------------------------
    # State for the page
    # ------------------------------------------------------------------

    def mod_state(self) -> dict[str, Any]:
        from civ_mcp.mentor.game import observer_mod as om
        from civ_mcp.sources.paths import get_mods_dir

        mods_dir = get_mods_dir()
        dest = mods_dir / om.MOD_FOLDER
        if not self._expected_fp:  # generating the mod to hash it takes a moment; it never changes while we run
            self._expected_fp = om.expected_fingerprint()
        return {
            "installed": om.installed_fingerprint(dest),
            "expected": self._expected_fp,
            "path": str(dest),
            "mods_dir": str(mods_dir),
            "mods_dir_exists": mods_dir.is_dir(),
            "name": om.MOD_NAME,
            "last_export": self.last_export,
        }

    def components_state(self) -> dict[str, Any]:
        from civ_mcp.mentor.checks import qoder_logged_in
        from civ_mcp.mentor.llm.cli_backend import resolve_agy_cli, resolve_qoder_cli
        from civ_mcp.mentor.stt.sensevoice import find_model_files

        model = find_model_files(self.cfg.sensevoice_dir)
        provider = self.cfg.providers.get("qodercn")
        qexe, qreason = resolve_qoder_cli(
            provider.cli if provider else "",
            [self.cfg.qoder_dir, self.cfg.legacy_tool_dirs["qoder"]],
        )
        agy = self.cfg.providers.get("agy")
        agy_exe, agy_reason = resolve_agy_cli(agy.cli if agy else "")
        return {
            "sensevoice": {
                "ready": model is not None,
                "path": str(self.cfg.sensevoice_dir),
            },
            "qoder": {
                "cli": qexe,
                "reason": qreason,
                "logged_in": qoder_logged_in(self.cfg),
                "models": self.qoder_model_list,
            },
            "agy": {"cli": agy_exe, "reason": agy_reason},
        }

    def paths(self) -> dict[str, str]:
        from civ_mcp.mentor import app
        from civ_mcp.sources.paths import get_data_dir, get_mods_dir, get_saves_root_dir

        root = get_data_dir()
        return {
            "data_dir": str(self.cfg.data_dir),
            "data_root": str(root),
            "config": str(self.config_file),
            "logs_dir": str(app.logs_dir(self.cfg)),
            "mods_dir": str(get_mods_dir()),
            "engine_log": str(self.cfg.data_dir / "engine.log"),
            "exports": str(self.cfg.data_dir / "exports"),
            "tools": str(self.cfg.tools_dir),
            "matches": str(root / "matches"),
            "captures": str(root / "captures"),
            "backups": str(root / "exports"),
            "saves": str(get_saves_root_dir()),
            "agy_workdir": str(self.cfg.data_dir / "agy-workdir"),
        }

    def state(self) -> dict[str, Any]:
        return {
            "version": __version__,
            "frozen": bool(getattr(sys, "frozen", False)),
            "engine": {
                "state": self.engine_state,
                "pid": self.engine.proc.pid
                if self.engine and self.engine.proc and self.engine.alive
                else None,
                "ready": self.engine_ready,
                "status": self.engine_status,
                "fatal": self.engine_fatal,
                "restart_needed": self.restart_needed,
            },
            "settings": settings_view(self.cfg),
            "panel": dataclasses.asdict(self.cfg.panel),
            "depth": self.cfg.coach.depth,
            "models": models_view(self.cfg),
            "advisor": self.advisor_state(),
            "tools": self.tools_state(),
            "config_exists": self.config_file.exists(),
            "config_error": self.config_error,
            "options": {
                "edge_voices": EDGE_VOICES,
                "hotkey_presets": HOTKEY_PRESETS,
                "teaching_levels": TEACHING_LEVELS,
                "devices": self.devices,
                "sapi_voices": self.sapi_voice_list,
                "qoder_models": self.qoder_model_list,
                "kinds": [(k, KIND_LABELS[k]) for k in PROVIDER_KINDS],
                "efforts_by_kind": {k: list(v) for k, v in EFFORTS_BY_KIND.items()},
                "effort_labels": EFFORT_LABELS,
                "effort_styles": [(s, EFFORT_STYLE_LABELS[s]) for s in EFFORT_STYLES],
                "vision_by_kind": VISION_BY_KIND,
                "provider_presets": PROVIDER_PRESETS,
            },
            "checks": self.checks,
            "checks_at": self.checks_at,
            "mod": self.mod_state(),
            "components": self.components_state(),
            "tasks": self.tasks,
            "transcript": list(self.transcript),
            "logs": list(self.logs)[-300:],
            "paths": self.paths(),
            "shots": self.shots_dir is not None,
        }

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------

    def action(self, name: str, body: dict[str, Any]) -> dict[str, Any]:
        handlers: dict[str, Callable[[dict[str, Any]], Any]] = {
            "engine_start": lambda b: self.engine_start(),
            "engine_stop": lambda b: self.engine_stop(),
            "engine_restart": lambda b: self.engine_restart(),
            "ask": lambda b: self.engine_command(
                {
                    "cmd": "ask",
                    "text": str(b.get("text", ""))[:2000],
                    "speak": bool(b.get("speak", True)),
                }
            ),
            "ptt": lambda b: self.engine_command(
                {"cmd": "ptt", "down": bool(b.get("down"))}
            ),
            "interrupt": lambda b: self.engine_command({"cmd": "interrupt"}),
            "briefing": lambda b: self.engine_command({"cmd": "briefing"}),
            "clear_history": lambda b: self._clear_history(),
            "set_depth": lambda b: self.set_depth(str(b.get("level", ""))),
            "save_settings": lambda b: self.save_settings(dict(b.get("values") or {})),
            "reset_settings": lambda b: self.reset_settings(),
            "set_secret": lambda b: self.set_secret(
                str(b.get("provider", "")), str(b.get("value", ""))
            ),
            "delete_secret": lambda b: self.delete_secret(str(b.get("provider", ""))),
            "save_models": lambda b: self.save_models(dict(b.get("draft") or {})),
            "list_models": lambda b: self.run_task(
                "list_models",
                self._task_list_models,
                **dict(zip(("cfg", "keys"), self._draft(b))),
                provider=str(b.get("provider", "")),
            ),
            "test_model": lambda b: self.run_task(
                "test_model",
                self._task_test_model,
                **dict(zip(("cfg", "keys"), self._draft(b))),
                provider=str(b.get("provider", "")),
                model=str(b.get("model", "")),
                effort=str(b.get("effort", "")),
                row=str(b.get("row", "")),
            ),
            "window_prefs": lambda b: self.window_prefs(b),
            "tools_dir": lambda b: self.set_tools_dir(str(b.get("dir", ""))),
            "pick_folder": lambda b: self.pick_folder(
                str(b.get("which", "")), str(b.get("start", ""))
            ),
            "run_checks": lambda b: self.run_task(
                "checks", self._task_checks, online=bool(b.get("online"))
            ),
            "install_mod": lambda b: self.run_task(
                "install_mod", self._task_install_mod
            ),
            "uninstall_mod": lambda b: self._uninstall_mod(),
            "export_mod": lambda b: self.run_task("export_mod", self._task_export_mod),
            "download_model": lambda b: self.run_task(
                "download_model",
                self._task_download_model,
                mirror=str(b.get("mirror", "")),
                proxy=str(b.get("proxy", "")),
                force=bool(b.get("force")),
            ),
            "install_qoder": lambda b: self.run_task(
                "install_qoder", self._task_install_qoder, proxy=str(b.get("proxy", ""))
            ),
            "qoder_login": lambda b: self._qoder_login(),
            "qoder_status": lambda b: self.run_task(
                "qoder_status", self._task_qoder_status
            ),
            "qoder_models": lambda b: self.run_task(
                "qoder_models", self._task_qoder_models
            ),
            "tts_test": lambda b: self.run_task(
                "tts_test", self._task_tts_test, text=str(b.get("text", ""))[:300]
            ),
            "mic_test": lambda b: self.run_task(
                "mic_test", self._task_mic_test, seconds=float(b.get("seconds", 4))
            ),
            "bench": lambda b: self.run_task("bench", self._task_bench),
            "briefing_preview": lambda b: self._briefing_preview(),
            "sapi_voices": lambda b: self.run_task(
                "sapi_voices", self._task_sapi_voices
            ),
            "refresh_devices": lambda b: self._refresh_devices(),
            "open_sound_settings": lambda b: self._open_sound_settings(),
            "install_deps": lambda b: self.run_task(
                "install_deps", self._task_install_deps
            ),
            # the agy advisor
            "advisor_save": lambda b: self.advisor_save(
                dict(b.get("values") or {}), sync=bool(b.get("sync"))
            ),
            "agy_sync": lambda b: self.run_task("agy_sync", self._task_agy_sync),
            "agy_status": lambda b: self.run_task("agy_status", self._task_agy_status),
            "agy_models": lambda b: self.run_task("agy_models", self._task_agy_models),
            "term_start": lambda b: self.term_start(
                str(b.get("mode", "agy")),
                str(b.get("resume_id") or ""),
                int(b.get("cols") or 100),
                int(b.get("rows") or 30),
            ),
            "term_input": lambda b: self.term_input(str(b.get("data", ""))),
            "term_resize": lambda b: self.terminal.resize(
                int(b.get("cols") or 100), int(b.get("rows") or 30)
            ),
            "term_stop": lambda b: {"stopped": self.terminal.stop()},
            "conversations": lambda b: self.run_task(
                "conversations",
                self._task_conversations,
                sort=str(b.get("sort", "age")),
            ),
            "conv_meta": lambda b: self._conv_meta(b),
            "conv_compact": lambda b: self.run_task(
                "conv_compact",
                self._task_conv_compact,
                ids=[str(i) for i in b.get("ids") or []],
                delete_backups=bool(b.get("delete_backups")),
            ),
            "conv_clean": lambda b: self.run_task(
                "conv_clean",
                self._task_conv_clean,
                ids=[str(i) for i in b.get("ids") or []],
                older_than=str(b.get("older_than") or ""),
                keep_recent=int(b.get("keep_recent") or 0),
            ),
            "matches": lambda b: self.run_task("matches", self._task_matches),
            "context_set": lambda b: self._context_set(b),
            "match_archive": lambda b: self.run_task(
                "match_archive", self._task_match_archive, name=str(b.get("name") or "")
            ),
            "match_rename": lambda b: self._match_rename(b),
            "match_delete": lambda b: self._match_delete(b),
            "sources": lambda b: self.run_task("sources", self._task_sources),
            "storage": lambda b: self.run_task("storage", self._task_storage),
            "storage_clear": lambda b: self._storage_clear(str(b.get("bucket", ""))),
            "storage_export": lambda b: self.run_task(
                "storage_export", self._task_storage_export
            ),
            "data_dir": lambda b: self.run_task(
                "data_dir", self._task_data_dir, new_dir=str(b.get("dir") or "")
            ),
            "open_path": lambda b: self._open_path(
                str(b.get("which", "")), str(b.get("path") or "")
            ),
            "create_shortcut": lambda b: self._create_shortcut(),
            "client_log": lambda b: self._client_log(
                str(b.get("level", "info")), str(b.get("text", ""))
            ),
            "_shot": lambda b: self._shot(str(b.get("page", "page"))),
            "_shots_done": lambda b: self._shots_done(),
        }
        handler = handlers.get(name)
        if handler is None:
            raise KeyError(f"unknown action {name!r}")
        result = handler(body)
        return result if isinstance(result, dict) else {"result": result}

    def _client_log(self, level: str, text: str) -> dict[str, Any]:
        """Errors from the page's own script, so they show up in the log and in gui-console.log."""
        level = level if level in ("debug", "info", "warning", "error") else "info"
        text = text[:1000]
        log.log(logging.ERROR if level == "error" else logging.INFO, "page: %s", text)
        self._log(level, text, "page")
        return {"logged": True}

    def _clear_history(self) -> dict[str, Any]:
        """Forget the conversation: the panel's list and the mentor's memory."""
        from civ_mcp.mentor.brain.mentor import MEMORY_FILE

        self.transcript.clear()
        if self.engine is not None and self.engine.alive:
            self.engine.send({"cmd": "clear_history"})
        else:  # the memory kept for the next start
            with contextlib.suppress(OSError):
                (self.cfg.data_dir / MEMORY_FILE).unlink(missing_ok=True)
        return {"cleared": True}

    def _remember_depth(self, level: str) -> None:
        """Keep the thinking depth in the config file; the running mentor already has it."""
        from civ_mcp.mentor.config import DEPTH_LEVELS

        if level not in DEPTH_LEVELS or level == self.cfg.coach.depth:
            return
        try:
            self._save(
                merge_settings(self.cfg, {"coach": {"depth": level}}),
                engine_affected=False,
            )
        except (OSError, ValueError) as exc:
            self._log("warning", f"保存思考深度失败：{exc}")

    def set_depth(self, level: str) -> dict[str, Any]:
        """The home page's 思考深度 buttons: takes effect at once, no restart."""
        from civ_mcp.mentor.config import DEPTH_LEVELS

        if level not in DEPTH_LEVELS:
            raise ValueError(f"未知的思考深度：{level}")
        self._remember_depth(level)
        sent = False
        if self.engine is not None and self.engine.alive:
            self.engine.send({"cmd": "set_depth", "level": level})
            sent = True
        return {"depth": level, "sent": sent}

    def _conv_meta(self, b: dict[str, Any]) -> dict[str, Any]:
        from civ_mcp.mentor.advisor import agy

        def text(key: str) -> str | None:
            return None if b.get(key) is None else str(b[key])

        entry = agy.save_conversation_meta(
            str(b.get("id", "")),
            alias=text("alias"),
            note=text("note"),
            match_id=text("match_id"),
            pinned=None if b.get("pinned") is None else bool(b["pinned"]),
        )
        return {"meta": entry}

    def _context_set(self, b: dict[str, Any]) -> dict[str, Any]:
        from civ_mcp.mentor.advisor import matches

        turn = b.get("target_turn")
        return matches.set_context(
            self._live_logs(),
            match_id=None if b.get("match_id") is None else str(b["match_id"]),
            target_turn=int(turn) if turn not in (None, "") else None,
            reset_turn=bool(b.get("reset_turn")),
            selected_save=None
            if b.get("selected_save") is None
            else str(b["selected_save"]),
        )

    def _match_rename(self, b: dict[str, Any]) -> dict[str, Any]:
        from civ_mcp.mentor.advisor import matches

        notes = b.get("notes")
        return {
            "message": matches.rename(
                str(b.get("id", "")),
                str(b.get("name", "")),
                None if notes is None else str(notes),
            )
        }

    def _match_delete(self, b: dict[str, Any]) -> dict[str, Any]:
        from civ_mcp.mentor.advisor import matches

        return {"message": matches.delete(str(b.get("id", "")))}

    def _storage_clear(self, bucket: str) -> dict[str, Any]:
        from civ_mcp.mentor.advisor import storage

        message = storage.clear_bucket(bucket)
        self._log("info", message)
        return {"message": message}

    def _uninstall_mod(self) -> dict[str, Any]:
        from civ_mcp.mentor.game import observer_mod as om
        from civ_mcp.sources.paths import get_mods_dir

        removed = om.uninstall_mod(get_mods_dir())
        self._log("info", "观察 Mod 已卸载" if removed else "观察 Mod 本来就没有安装")
        self._refresh_checks_soon()
        self.hub.publish("state_changed")
        return {"removed": removed}

    def _qoder_login(self) -> dict[str, Any]:
        exe = self._qoder_exe()
        workdir = self.cfg.data_dir / "cli-workdir" / "qodercn"
        workdir.mkdir(parents=True, exist_ok=True)
        winutil.open_console([exe, "login"], cwd=workdir, title="Qoder CN 登录")
        self._log("info", "已打开 Qoder 登录窗口；在浏览器里登录后回到这里点“检查登录”")
        return {"opened": True}

    def _briefing_preview(self) -> dict[str, Any]:
        if (
            self.engine is not None
            and self.engine.alive
            and self.engine_state == "running"
        ):
            self.engine.send({"cmd": "dump_briefing"})
            return {"via": "engine"}
        return self.run_task("briefing_preview", self._task_briefing_preview)

    def _refresh_devices(self) -> dict[str, Any]:
        self._load_devices()
        return {"devices": self.devices}

    def _open_path(self, which: str, path: str = "") -> dict[str, Any]:
        paths = self.paths()
        if which == "save_folder":  # a folder inside the game's save folder
            root = Path(paths["saves"]).resolve()
            target = Path(path).resolve()
            if target != root and root not in target.parents:
                raise ValueError("只能打开游戏存档文件夹里面的位置")
        elif which in paths:
            target = Path(paths[which])
        else:
            raise ValueError(f"unknown path {which!r}")
        if which in (
            "exports",
            "data_dir",
            "data_root",
            "mods_dir",
            "tools",
            "matches",
            "captures",
            "backups",
            "agy_workdir",
        ):
            target.mkdir(parents=True, exist_ok=True)
        if which == "config" and not target.exists():
            save_config(self.cfg, target)
        winutil.open_path(target, select=which in ("config", "engine_log"))
        return {"opened": str(target)}

    def shortcut_target(self) -> tuple[Path, str, Path]:
        """(program, arguments, working directory) for a desktop shortcut."""
        if getattr(sys, "frozen", False):
            exe = Path(sys.executable)
            return exe, "", exe.parent
        exe = Path(sys.executable)
        pyw = exe.with_name("pythonw.exe")
        repo = Path(__file__).resolve().parents[4]
        return (pyw if pyw.exists() else exe), "-m civ_mcp.mentor gui", repo

    def _create_shortcut(self) -> dict[str, Any]:
        target, args, workdir = self.shortcut_target()
        icon = target if getattr(sys, "frozen", False) else None
        link = winutil.desktop_dir() / "文明6语音导师.lnk"
        winutil.create_shortcut(
            link,
            target,
            args=args,
            workdir=workdir,
            icon=icon,
            description="文明6 语音导师控制面板",
        )
        self._log("info", f"已在桌面创建快捷方式：{link}")
        return {"path": str(link)}

    # -- screenshot self-test (civ-mentor gui --screenshot DIR) -------------

    def _shot(self, page: str) -> dict[str, Any]:
        if self.shots_dir is None:
            raise RuntimeError("screenshot mode is off")
        from civ_mcp.mentor.gui.app import WINDOW_TITLE

        if not re.match(r"^[a-z0-9_-]{1,40}$", page):
            raise ValueError("bad page name")
        path = self.shots_dir / f"{page}.png"
        ok = winutil.capture_own_window(WINDOW_TITLE, path)
        return {"saved": str(path) if ok else ""}

    def _shots_done(self) -> dict[str, Any]:
        if self.shots_dir is None:
            raise RuntimeError("screenshot mode is off")
        from civ_mcp.mentor.gui.app import WINDOW_TITLE

        threading.Timer(0.3, lambda: winutil.close_own_window(WINDOW_TITLE)).start()
        return {"closing": True}
