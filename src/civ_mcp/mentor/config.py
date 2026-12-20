"""Configuration for the voice mentor.

The file lives at ``<data dir>/mentor.toml`` (default ``~/.civ6-mcp/mentor.toml``).
Every key is optional: anything missing keeps the default defined here.
Secrets never go in the file; they come from an environment variable or the
Windows Credential Manager (via ``keyring``).
"""

from __future__ import annotations

import copy
import dataclasses
import json
import logging
import os
import re
import shutil
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from civ_mcp.sources.paths import get_data_dir

log = logging.getLogger(__name__)

CONFIG_FILENAME = "mentor.toml"
KEYRING_SERVICE = "civ6-mentor"

# openai = Responses API (api.openai.com); openai_chat = any OpenAI-compatible
# Chat Completions endpoint (SiliconFlow, DeepSeek, DashScope, ...); qodercn and
# agy are agent CLIs driven over their stream-json protocol.
PROVIDER_KINDS = ("openai", "openai_chat", "qodercn", "agy")
HTTP_KINDS = ("openai", "openai_chat")
BUILTIN_PROVIDERS = ("openai", "qodercn", "agy")

# "" = the model's own default. Which levels a model accepts depends on the provider.
EFFORT_LEVELS = ("", "none", "minimal", "low", "medium", "high", "xhigh", "max")
EFFORTS_BY_KIND = {
    "openai": ("", "none", "minimal", "low", "medium", "high", "xhigh"),
    "openai_chat": ("", "none", "minimal", "low", "medium", "high", "xhigh", "max"),
    "qodercn": ("", "none", "low", "medium", "high", "xhigh", "max"),
    "agy": ("", "none", "low", "medium", "high", "xhigh", "max"),
}
# How an OpenAI-compatible endpoint takes the effort: "" = guess from the address.
EFFORT_STYLES = ("", "reasoning_effort", "enable_thinking", "thinking_type", "none")
# Whether a chain entry gets the game screenshot unless it says otherwise.
VISION_BY_KIND = {"openai": True, "openai_chat": False, "qodercn": True, "agy": False}

ROLE_NAMES = ("fast", "strategist", "briefing")
MCP_PROFILES = ("readonly", "compact", "full")
AGY_MODES = ("turbo", "auto", "accept-edits", "plan", "")
LOG_SCOPES = ("fair", "self", "all")  # civ_mcp.settings.VALID_LOG_SCOPES

_PROVIDER_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


@dataclass
class HotkeyConfig:
    push_to_talk: list[str] = field(default_factory=lambda: ["ralt", "xbutton2"])
    mode: str = "push_to_talk"  # push_to_talk | call
    poll_ms: int = 10


@dataclass
class AudioConfig:
    input_device: str = ""
    output_device: str = ""
    preroll_ms: int = 300
    mic_always_on: bool = True
    min_utterance_ms: int = 350
    max_utterance_s: int = 30


@dataclass
class SttConfig:
    engine: str = "sensevoice"  # sensevoice (local) | openai (cloud, any OpenAI-compatible provider)
    fallback: str = "openai"
    provider: str = "openai"  # which provider the cloud engine uses
    openai_model: str = "gpt-transcribe"  # the cloud model
    sensevoice_dir: str = ""  # "" = <tools>/sensevoice
    num_threads: int = 2
    language: str = "zh"


@dataclass
class TtsConfig:
    engine: str = "edge"  # edge | sapi
    fallback: str = "sapi"
    edge_voice: str = "zh-CN-XiaoxiaoNeural"
    edge_rate: str = "+10%"
    edge_proxy: str = ""
    sapi_voice: str = ""
    volume: float = 1.0


@dataclass
class VisionConfig:
    on_keypress: bool = True
    max_edge: int = 1280
    detail: str = "auto"
    jpeg_quality: int = 80
    mark_cursor: bool = True


@dataclass
class GameConfig:
    logs_dir: str = ""
    local_player: str = (
        ""  # player id, nickname or civ (the agy advisor also takes names)
    )
    scope: str = "fair"
    use_tuner: bool = False
    poll_ms: int = 200


DEPTH_LEVELS = ("fast", "normal", "deep", "custom")  # brain.prompts.DEPTHS


@dataclass
class CoachConfig:
    turn_briefing: bool = True
    teaching_level: str = "normal"  # off | light | normal | intense
    # How hard deep analysis thinks: fast (not at all) | normal (a little) |
    # deep (long) | custom (each model's own effort from the 模型 page).
    # Changed from the panel, by voice or in game without a restart.
    depth: str = "normal"
    max_proactive_per_turn: int = 2
    briefing_refresh_s: float = 15.0
    briefing_max_chars: int = 12000


@dataclass
class HudConfig:
    enabled: bool = True
    font_size: int = 18
    width_ratio: float = 0.62
    bottom_margin: int = 150
    opacity: float = 0.92
    # An answer stays on screen long enough to be read at this many characters
    # a second (at least 6 s, at most 90 s), and for as long as it is spoken.
    read_chars_per_s: float = 5.0


@dataclass
class PanelConfig:
    auto_start: bool = True  # the control panel starts the mentor as soon as it opens
    always_on_top: bool = False
    opacity: float = 1.0


@dataclass
class ToolsConfig:
    dir: str = ""  # where downloads go; "" = the "tools" folder next to the program


@dataclass
class AdvisorConfig:
    """The agy advisor: Antigravity's CLI in the panel's terminal, reading the game via civ6-mcp."""

    mcp_server_name: str = "civ6"
    mcp_profile: str = "readonly"  # readonly | compact (read-only, fewer tools) | full
    log_scope: str = (
        "fair"  # fair = what you can see | self = only you | all = every player
    )
    agy_mode: str = (
        "turbo"  # turbo (no permission prompts) | auto | accept-edits | plan | ""
    )
    agy_model: str = ""
    agy_effort: str = ""
    auto_launch: bool = True  # opening the agy page starts agy in the terminal
    font_size: int = 13


@dataclass
class ChainEntry:
    """One model in a stage's fallback chain."""

    provider: str
    model: str = ""
    effort: str | None = (
        None  # None: not given (older files), the role's reasoning_effort applies
    )
    vision: bool | None = None  # None: the provider kind's default (VISION_BY_KIND)

    @property
    def label(self) -> str:
        return f"{self.provider}:{self.model or 'default'}"


@dataclass
class ProviderConfig:
    kind: str = "openai"
    label: str = ""  # name shown in the panel; "" = the table name
    api_key_env: str = ""
    keyring_user: str = ""  # "" = the table name
    base_url: str = ""
    proxy: str = ""
    cli: str = ""
    extra_args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    keep_warm: bool = (
        True  # CLI providers: keep one process started ahead of the next question
    )
    effort_style: str = (
        ""  # openai_chat: how the endpoint takes the effort (EFFORT_STYLES)
    )
    models: list[str] = field(
        default_factory=list
    )  # names offered in the panel's lists
    extra_body: dict[str, Any] = field(default_factory=dict)  # added to every request
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class RoleConfig:
    chain: list[ChainEntry] = field(default_factory=list)
    reasoning_effort: str = ""  # effort for entries that do not give their own
    service_tier: str = ""
    max_output_tokens: int = 400
    temperature: float | None = None
    enabled: bool = True
    timeout_s: float = 30.0


def _default_providers() -> dict[str, ProviderConfig]:
    return {
        "openai": ProviderConfig(
            kind="openai",
            label="OpenAI",
            api_key_env="OPENAI_API_KEY",
            keyring_user="openai",
        ),
        "qodercn": ProviderConfig(kind="qodercn", label="Qoder CN", cli=""),
        "agy": ProviderConfig(kind="agy", label="Antigravity（agy）", cli="agy"),
    }


def _default_roles() -> dict[str, RoleConfig]:
    return {
        "fast": RoleConfig(
            # Backup when OpenAI has no key or fails: Qoder CN's DeepSeek-Flash with thinking off
            # starts answering in ~1.4 s once its spare process is warm (measured 2026-12-20).
            chain=[
                ChainEntry("openai", "gpt-6-luna", "none"),
                ChainEntry("qodercn", "DeepSeek-Flash", "none"),
            ],
            reasoning_effort="none",
            max_output_tokens=350,
            timeout_s=20.0,
        ),
        "strategist": RoleConfig(
            chain=[
                ChainEntry("agy", "gemini-4-neon-high", "low"),
                ChainEntry("qodercn", "", ""),
                ChainEntry("openai", "gpt-6.1-terra", "low"),
            ],
            reasoning_effort="low",
            max_output_tokens=1200,
            timeout_s=180.0,
        ),
        # Turn reminders. An empty chain uses the fast answers' models (and their warm process).
        "briefing": RoleConfig(chain=[], max_output_tokens=350, timeout_s=30.0),
    }


def app_dir() -> Path:
    """The program's folder: CivMentor.exe's folder, or the repository root when run from source."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    root = Path(__file__).resolve().parents[3]
    if (root / "pyproject.toml").is_file():
        return root
    return get_data_dir() / "mentor"  # installed as a package: no folder of our own


def default_tools_dir() -> Path:
    return app_dir() / "tools"


@dataclass
class MentorConfig:
    hotkey: HotkeyConfig = field(default_factory=HotkeyConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    stt: SttConfig = field(default_factory=SttConfig)
    tts: TtsConfig = field(default_factory=TtsConfig)
    vision: VisionConfig = field(default_factory=VisionConfig)
    game: GameConfig = field(default_factory=GameConfig)
    coach: CoachConfig = field(default_factory=CoachConfig)
    hud: HudConfig = field(default_factory=HudConfig)
    panel: PanelConfig = field(default_factory=PanelConfig)
    tools: ToolsConfig = field(default_factory=ToolsConfig)
    advisor: AdvisorConfig = field(default_factory=AdvisorConfig)
    providers: dict[str, ProviderConfig] = field(default_factory=_default_providers)
    roles: dict[str, RoleConfig] = field(default_factory=_default_roles)
    data_dir: Path = field(default_factory=lambda: get_data_dir() / "mentor")
    source_path: Path | None = None

    @property
    def tools_dir(self) -> Path:
        return (
            Path(self.tools.dir).expanduser()
            if self.tools.dir.strip()
            else default_tools_dir()
        )

    @property
    def sensevoice_dir(self) -> Path:
        return (
            Path(self.stt.sensevoice_dir).expanduser()
            if self.stt.sensevoice_dir
            else self.tools_dir / "sensevoice"
        )

    @property
    def qoder_dir(self) -> Path:
        return self.tools_dir / "qoder"

    @property
    def legacy_tool_dirs(self) -> dict[str, Path]:
        """Where versions before the tools folder put the downloads."""
        return {
            "sensevoice": self.data_dir / "models" / "sensevoice",
            "qoder": self.data_dir / "bin",
        }

    @property
    def trace_path(self) -> Path:
        return self.data_dir / "trace.jsonl"

    def provider_label(self, name: str) -> str:
        p = self.providers.get(name)
        return (p.label if p is not None and p.label else "") or name

    def entry_effort(self, role: RoleConfig, entry: ChainEntry) -> str:
        """The effort an entry runs with."""
        if entry.effort is not None:
            return entry.effort
        effort = role.reasoning_effort
        provider = self.providers.get(entry.provider)
        if provider is not None and provider.kind == "qodercn" and effort != "none":
            return ""  # older files: Qoder only ever got "thinking off" from the role
        return effort

    def entry_vision(self, entry: ChainEntry) -> bool:
        if entry.vision is not None:
            return entry.vision
        provider = self.providers.get(entry.provider)
        return VISION_BY_KIND.get(provider.kind if provider else "", False)


def default_config_path() -> Path:
    return get_data_dir() / CONFIG_FILENAME


def _coerce(current: Any, value: Any, where: str) -> Any:
    """Convert a TOML value to the type of the field's current value."""
    if current is None:
        return value
    if isinstance(current, bool):
        if not isinstance(value, bool):
            raise ValueError(f"{where}: expected true/false, got {value!r}")
        return value
    if isinstance(current, int) and not isinstance(current, bool):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{where}: expected a number, got {value!r}")
        return int(value)
    if isinstance(current, float):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{where}: expected a number, got {value!r}")
        return float(value)
    if isinstance(current, str):
        if not isinstance(value, str):
            raise ValueError(f"{where}: expected a string, got {value!r}")
        return value
    if isinstance(current, list):
        if isinstance(value, str):
            return [value]
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ValueError(f"{where}: expected a list of strings, got {value!r}")
        return list(value)
    if isinstance(current, dict):
        if not isinstance(value, dict):
            raise ValueError(f"{where}: expected a table, got {value!r}")
        return {str(k): str(v) for k, v in value.items()}
    return value


def parse_chain_entry(value: Any, where: str) -> ChainEntry:
    """``"provider:model"`` (older files) or ``{provider, model, effort, vision}``."""
    if isinstance(value, str):
        provider, _, model = value.strip().partition(":")
        if not provider:
            raise ValueError(f"{where}: empty entry")
        return ChainEntry(provider.strip(), model.strip())
    if not isinstance(value, dict):
        raise ValueError(
            f'{where}: expected "provider:model" or a table, got {value!r}'
        )
    provider = value.get("provider")
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError(f'{where}: needs provider = "..."')
    model = value.get("model", "")
    effort = value.get("effort")
    vision = value.get("vision")
    if not isinstance(model, str):
        raise ValueError(f"{where}.model: expected a string")
    if effort is not None and not isinstance(effort, str):
        raise ValueError(f"{where}.effort: expected a string")
    if vision is not None and not isinstance(vision, bool):
        raise ValueError(f"{where}.vision: expected true/false")
    for key in value:
        if key not in ("provider", "model", "effort", "vision"):
            log.warning("Unknown config key %s.%s (ignored)", where, key)
    return ChainEntry(
        provider.strip(),
        model.strip(),
        effort.strip() if isinstance(effort, str) else None,
        vision,
    )


def _merge_dataclass(target: Any, values: dict[str, Any], where: str) -> None:
    known = {f.name: f for f in dataclasses.fields(target)}
    for key, value in values.items():
        if key not in known:
            log.warning("Unknown config key %s.%s (ignored)", where, key)
            continue
        current = getattr(target, key)
        if dataclasses.is_dataclass(current) and isinstance(value, dict):
            _merge_dataclass(current, value, f"{where}.{key}")
            continue
        if key == "temperature" and value is not None:
            setattr(target, key, float(value))
            continue
        if key == "chain":
            if isinstance(value, (str, dict)):
                value = [value]
            if not isinstance(value, list):
                raise ValueError(f"{where}.chain: expected a list")
            setattr(
                target,
                key,
                [
                    parse_chain_entry(v, f"{where}.chain[{i}]")
                    for i, v in enumerate(value)
                ],
            )
            continue
        if key == "extra_body":
            if not isinstance(value, dict):
                raise ValueError(f"{where}.extra_body: expected a table")
            setattr(target, key, copy.deepcopy(value))
            continue
        setattr(target, key, _coerce(current, value, f"{where}.{key}"))


_SECTIONS = (
    "hotkey",
    "audio",
    "stt",
    "tts",
    "vision",
    "game",
    "coach",
    "hud",
    "panel",
    "tools",
    "advisor",
)


def config_from_dict(raw: dict[str, Any]) -> MentorConfig:
    cfg = MentorConfig()
    for section in _SECTIONS:
        values = raw.get(section)
        if values is None:
            continue
        if not isinstance(values, dict):
            raise ValueError(f"[{section}] must be a table")
        _merge_dataclass(getattr(cfg, section), values, section)

    for name, values in (raw.get("providers") or {}).items():
        if not isinstance(values, dict):
            raise ValueError(f"[providers.{name}] must be a table")
        provider = cfg.providers.get(name) or ProviderConfig(
            kind=str(values.get("kind", name))
        )
        _merge_dataclass(provider, values, f"providers.{name}")
        cfg.providers[name] = provider

    for name, values in (raw.get("roles") or {}).items():
        if not isinstance(values, dict):
            raise ValueError(f"[roles.{name}] must be a table")
        role = cfg.roles.get(name) or RoleConfig()
        _merge_dataclass(role, values, f"roles.{name}")
        cfg.roles[name] = role

    if "data_dir" in raw:
        cfg.data_dir = Path(str(raw["data_dir"])).expanduser()
    validate_config(cfg)
    return cfg


def validate_config(cfg: MentorConfig) -> None:
    if cfg.hotkey.mode not in ("push_to_talk", "call"):
        raise ValueError("hotkey.mode must be push_to_talk or call")
    for key in ("engine", "fallback"):
        value = getattr(cfg.stt, key)
        if value not in ("sensevoice", "openai") and not (
            key == "fallback" and value == ""
        ):
            raise ValueError(f"stt.{key} must be sensevoice or openai")
    if cfg.tts.engine not in ("edge", "sapi"):
        raise ValueError("tts.engine must be edge or sapi")
    if cfg.coach.teaching_level not in ("off", "light", "normal", "intense"):
        raise ValueError("coach.teaching_level must be off, light, normal or intense")
    if cfg.coach.depth not in DEPTH_LEVELS:
        raise ValueError("coach.depth must be fast, normal, deep or custom")
    if not 1.0 <= cfg.hud.read_chars_per_s <= 30.0:
        raise ValueError("hud.read_chars_per_s must be between 1 and 30")
    if not 0.3 <= cfg.panel.opacity <= 1.0:
        raise ValueError("panel.opacity must be between 0.3 and 1.0")
    if cfg.advisor.mcp_profile not in MCP_PROFILES:
        raise ValueError(
            f"advisor.mcp_profile must be one of {', '.join(MCP_PROFILES)}"
        )
    if cfg.advisor.agy_mode not in AGY_MODES:
        raise ValueError(
            'advisor.agy_mode must be turbo, auto, accept-edits, plan or ""'
        )
    if cfg.advisor.log_scope not in LOG_SCOPES:
        raise ValueError("advisor.log_scope must be fair, self or all")
    if not 10 <= cfg.advisor.font_size <= 24:
        raise ValueError("advisor.font_size must be between 10 and 24")
    if cfg.advisor.agy_effort not in EFFORTS_BY_KIND["agy"]:
        raise ValueError(
            f"advisor.agy_effort {cfg.advisor.agy_effort!r} is not an effort level"
        )
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", cfg.advisor.mcp_server_name):
        raise ValueError(
            "advisor.mcp_server_name may only use letters, digits, - and _"
        )
    for name, provider in cfg.providers.items():
        if not _PROVIDER_NAME_RE.match(name):
            raise ValueError(
                f"provider name {name!r}: use 1-32 letters, digits, - or _"
            )
        if provider.kind not in PROVIDER_KINDS:
            raise ValueError(
                f"providers.{name}.kind must be one of {', '.join(PROVIDER_KINDS)}"
            )
        if provider.effort_style not in EFFORT_STYLES:
            raise ValueError(
                f"providers.{name}.effort_style must be one of "
                + ", ".join(s or '""' for s in EFFORT_STYLES)
            )
    if any(e in (cfg.stt.engine, cfg.stt.fallback) for e in ("openai",)):
        provider = cfg.providers.get(cfg.stt.provider)
        if provider is None or provider.kind not in HTTP_KINDS:
            raise ValueError(
                f"stt.provider {cfg.stt.provider!r} must name an OpenAI-compatible provider"
            )
    for role_name, role in cfg.roles.items():
        if role.reasoning_effort not in EFFORT_LEVELS:
            raise ValueError(
                f"roles.{role_name}.reasoning_effort {role.reasoning_effort!r} is not an effort level"
            )
        for i, entry in enumerate(role.chain):
            where = f"roles.{role_name}.chain[{i}]"
            if entry.provider not in cfg.providers:
                raise ValueError(f"{where} uses unknown provider {entry.provider!r}")
            if entry.effort is not None and entry.effort not in EFFORT_LEVELS:
                raise ValueError(f"{where}: {entry.effort!r} is not an effort level")


def load_config(path: Path | None = None) -> MentorConfig:
    """Load the config file if it exists, otherwise return defaults."""
    target = path or default_config_path()
    if not target.exists():
        cfg = MentorConfig()
        return cfg
    with target.open("rb") as fh:
        raw = tomllib.load(fh)
    cfg = config_from_dict(raw)
    cfg.source_path = target
    return cfg


def keyring_user(cfg: MentorConfig, provider_name: str) -> str:
    provider = cfg.providers.get(provider_name)
    return (provider.keyring_user if provider is not None else "") or provider_name


def get_secret(cfg: MentorConfig, provider_name: str) -> str | None:
    """API key for a provider: environment variable first, then keyring."""
    provider = cfg.providers.get(provider_name)
    if provider is None:
        return None
    if provider.api_key_env:
        value = os.environ.get(provider.api_key_env, "").strip()
        if value:
            return value
    user = keyring_user(cfg, provider_name)
    try:
        import keyring

        value = keyring.get_password(KEYRING_SERVICE, user)
    except Exception as exc:  # keyring backend missing or locked
        log.debug("keyring lookup failed for %s: %s", user, exc)
        return None
    return value.strip() if value else None


def set_secret(provider_name: str, secret: str, keyring_user: str = "") -> None:
    import keyring

    keyring.set_password(KEYRING_SERVICE, keyring_user or provider_name, secret)


def delete_secret(provider_name: str, keyring_user: str = "") -> bool:
    """Remove a stored key; False when there was none."""
    import keyring
    from keyring.errors import PasswordDeleteError

    try:
        keyring.delete_password(KEYRING_SERVICE, keyring_user or provider_name)
    except PasswordDeleteError:
        return False
    return True


def secret_source(cfg: MentorConfig, provider_name: str) -> str | None:
    """Where a provider's key comes from: "env", "keyring", or None."""
    provider = cfg.providers.get(provider_name)
    if provider is None:
        return None
    if provider.api_key_env and os.environ.get(provider.api_key_env, "").strip():
        return "env"
    return "keyring" if get_secret(cfg, provider_name) else None


CONFIG_TEMPLATE = """\
# civ-mentor 配置。删掉的项使用默认值；密钥不要写在这里。
# 模型、接口和各阶段用哪个模型，在控制面板的“模型”页设置最方便。

[hotkey]
push_to_talk = ["ralt", "xbutton2"]  # 任一组合按住即说话；可写 "ctrl+space"、"f8"、"xbutton1"
mode = "push_to_talk"                # push_to_talk 按住说话；call 通话模式（后续阶段）

[audio]
input_device = ""      # 空 = 跟随 Windows 默认设备（在 Windows 里换了，导师几秒内跟着换）
output_device = ""     # 也可填设备名的一部分来指定；找不到时改用 Windows 默认
preroll_ms = 300       # 按键前预留的录音，防止吞掉第一个字
mic_always_on = true   # 关掉后没有预留录音

[stt]
engine = "sensevoice"  # sensevoice（本地，免费）| openai（云端，任意 OpenAI 兼容接口）
fallback = "openai"    # 主引擎出错时的备选；"" 表示不用
provider = "openai"    # 云端识别用哪个接口（[providers.*] 里的名字）
openai_model = "gpt-transcribe"  # 云端识别模型，例如硅基流动的 FunAudioLLM/SenseVoiceSmall
sensevoice_dir = ""    # 空 = <工具文件夹>/sensevoice
num_threads = 2

[tts]
engine = "edge"        # edge（免费，联网）| sapi（Windows 自带，离线）
fallback = "sapi"
edge_voice = "zh-CN-XiaoxiaoNeural"
edge_rate = "+10%"
edge_proxy = ""        # edge-tts 一般直连即可

[vision]
on_keypress = true     # 问到屏幕本身（“屏幕上”“截图”）或读不到对局数据时，截一张游戏画面发给模型
max_edge = 1280
detail = "auto"

[game]
logs_dir = ""          # 空 = 自动（%LOCALAPPDATA%\\Firaxis Games\\Sid Meier's Civilization VI\\Logs）
local_player = ""      # 你的玩家编号（agy 顾问也认昵称或文明）；空 = 自动识别
scope = "fair"         # fair = 只用你自己界面能看到的信息
use_tuner = false      # 单机练习时可开；联机里 FireTuner 不可用

[coach]
turn_briefing = true
teaching_level = "normal"   # off | light | normal | intense
depth = "normal"            # 深度分析的思考深度：fast 快 | normal 中 | deep 深 | custom 按“模型”页
                            # （也可以在游戏里的“局势速览”或说“思考深度调到快”来改）
max_proactive_per_turn = 2

[hud]
enabled = true
font_size = 18
read_chars_per_s = 5        # 字幕按每秒读几个字留在屏幕上（至少 6 秒，说话时一直显示）

[panel]
auto_start = true      # 打开控制面板（CivMentor.exe）时自动启动导师
always_on_top = false  # 控制面板窗口置顶
opacity = 1.0          # 控制面板窗口不透明度（0.3 - 1）

[tools]
dir = ""               # 下载的工具（语音识别模型、Qoder 命令行）放哪里；空 = 程序旁边的 tools 文件夹

[advisor]              # agy 顾问：在面板的终端里用 Antigravity，通过 civ6-mcp 读对局
mcp_server_name = "civ6"
mcp_profile = "readonly"    # readonly 只读 | compact 只读精简 | full 全部工具（单机，可操作游戏）
log_scope = "fair"          # fair 只看你界面能看到的 | self 只看自己 | all 所有玩家（赛后复盘）
agy_mode = "turbo"          # turbo 不反复确认 | auto | accept-edits | plan
agy_model = ""
agy_effort = ""
auto_launch = true          # 打开“agy 顾问”页时自动启动 agy

# 接口：openai = OpenAI 官方 Responses 接口；openai_chat = 任意 OpenAI 兼容接口（硅基流动等）；
# qodercn、agy = 命令行。密钥用控制面板“模型”页或 civ-mentor set-key <名字> 存进凭据管理器。
[providers.openai]
kind = "openai"
api_key_env = "OPENAI_API_KEY"
base_url = ""
proxy = ""                        # 例如 "http://127.0.0.1:7890"

# [providers.siliconflow]         # 例子：硅基流动
# kind = "openai_chat"
# label = "硅基流动"
# base_url = "https://api.siliconflow.cn/v1"
# effort_style = "enable_thinking" # 思考强度怎么传：reasoning_effort | enable_thinking | thinking_type | none
# models = ["deepseek-ai/DeepSeek-V3"]
# extra_body = {}                 # 每次请求额外带上的参数

[providers.qodercn]
kind = "qodercn"
cli = ""                          # 留空自动找 qoderclicn（控制面板“组件”页可安装）
keep_warm = true                  # 导师运行时预先开好一个进程：回答约 1 秒出字，否则要等约 15 秒

[providers.agy]
kind = "agy"
cli = "agy"

# 各阶段的模型：从上到下依次尝试，前一个没有 key、没登录或出错时用下一个。
# effort = 思考强度："" 模型默认 | none 不思考（最快）| minimal | low | medium | high | xhigh | max
# vision = 是否把游戏截图发给这个模型（不看图的模型填 false）
[roles.fast]
chain = [
  { provider = "openai", model = "gpt-6-luna", effort = "none" },
  { provider = "qodercn", model = "DeepSeek-Flash", effort = "none" },
]
service_tier = ""                 # 填 "fast" 首字更快，价格翻倍（只对 OpenAI 官方）
max_output_tokens = 350

[roles.strategist]
chain = [
  { provider = "agy", model = "gemini-4-neon-high", effort = "low" },
  { provider = "qodercn", model = "", effort = "" },
  { provider = "openai", model = "gpt-6.1-terra", effort = "low" },
]
max_output_tokens = 1200
enabled = true

[roles.briefing]                  # 回合提醒；chain 为空 = 跟快速回答用同样的模型
chain = []
"""


def write_default_config(path: Path | None = None, *, force: bool = False) -> Path:
    target = path or default_config_path()
    if target.exists() and not force:
        raise FileExistsError(f"{target} already exists (use --force to overwrite)")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(CONFIG_TEMPLATE, encoding="utf-8")
    return target


# ---------------------------------------------------------------------------
# Saving (used by the control panel)
# ---------------------------------------------------------------------------

SAVED_HEADER = """\
# civ-mentor 配置，由控制面板保存：只写出与默认值不同的项，删掉任何一项即恢复默认值。
# 密钥不在这里（在 Windows 凭据管理器里）。上一个版本保存在同目录的 mentor.toml.bak。
"""


def _plain(value: Any) -> Any:
    """Dataclasses to tables, without the None values TOML cannot hold."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            f.name: _plain(getattr(value, f.name))
            for f in dataclasses.fields(value)
            if getattr(value, f.name) is not None
        }
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items() if v is not None}
    return value


def _diff_dataclass(current: Any, default: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for f in dataclasses.fields(current):
        value = getattr(current, f.name)
        base = getattr(default, f.name)
        if dataclasses.is_dataclass(value):
            sub = _diff_dataclass(value, base)
            if sub:
                out[f.name] = sub
        elif value != base:
            out[f.name] = _plain(value)
    return out


def config_to_dict(cfg: MentorConfig, *, only_changes: bool = True) -> dict[str, Any]:
    """The config as TOML-ready data; by default only what differs from the defaults."""
    default = MentorConfig()
    raw: dict[str, Any] = {}
    for section in _SECTIONS:
        current = getattr(cfg, section)
        values = (
            _diff_dataclass(current, getattr(default, section))
            if only_changes
            else _plain(current)
        )
        if values:
            raw[section] = values
    for table, defaults in (("providers", default.providers), ("roles", default.roles)):
        entries: dict[str, Any] = {}
        for name, item in getattr(cfg, table).items():
            base = defaults.get(name)
            if not only_changes:
                values = _plain(item)
            elif base is not None:
                values = _diff_dataclass(item, base)
            elif isinstance(item, ProviderConfig):  # a provider the user added
                values = {
                    "kind": item.kind,
                    **_diff_dataclass(item, ProviderConfig(kind=item.kind)),
                }
            else:
                values = _diff_dataclass(item, RoleConfig()) or {
                    "enabled": item.enabled
                }
            if values:
                entries[name] = values
        if entries:
            raw[table] = entries
    if cfg.data_dir != default.data_dir:
        raw["data_dir"] = str(cfg.data_dir)
    return raw


def _toml_key(key: str) -> str:
    return (
        key
        if key and all(c.isascii() and (c.isalnum() or c in "_-") for c in key)
        else json.dumps(key, ensure_ascii=False)
    )


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("config numbers must be finite")
        return repr(value)
    if isinstance(value, str):
        return json.dumps(
            value, ensure_ascii=False
        )  # a JSON string is a valid TOML basic string
    if isinstance(value, (list, tuple)):
        if value and all(isinstance(v, dict) for v in value):
            # One inline table per line keeps model chains readable.
            return "[\n" + "".join(f"  {_toml_value(v)},\n" for v in value) + "]"
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        if not value:
            return "{}"
        return (
            "{ "
            + ", ".join(
                f"{_toml_key(str(k))} = {_toml_value(v)}"
                for k, v in value.items()
                if v is not None
            )
            + " }"
        )
    raise TypeError(f"cannot write {type(value).__name__} to TOML")


def dump_toml(raw: dict[str, Any]) -> str:
    """Minimal TOML writer for the config's shapes (scalars, lists, inline tables)."""
    lines: list[str] = []
    for key, value in raw.items():
        if not isinstance(value, dict) and value is not None:
            lines.append(f"{_toml_key(key)} = {_toml_value(value)}")
    for key, value in raw.items():
        if not isinstance(value, dict):
            continue
        if key in ("providers", "roles"):
            for name, values in value.items():
                lines.append(f"\n[{key}.{_toml_key(name)}]")
                lines += [
                    f"{_toml_key(k)} = {_toml_value(v)}"
                    for k, v in values.items()
                    if v is not None
                ]
        else:
            lines.append(f"\n[{_toml_key(key)}]")
            lines += [
                f"{_toml_key(k)} = {_toml_value(v)}"
                for k, v in value.items()
                if v is not None
            ]
    return "\n".join(lines).lstrip("\n") + "\n"


def merge_settings(
    cfg: MentorConfig,
    changes: dict[str, Any],
    *,
    providers: dict[str, dict[str, Any]] | None = None,
) -> MentorConfig:
    """A new, validated config: ``cfg`` with ``changes`` ({section: {key: value}}) applied.

    ``providers``, when given, replaces the provider tables: a provider left out is
    removed (the built-in ones always exist, with their defaults).
    """
    raw = config_to_dict(cfg)
    if providers is not None:
        raw["providers"] = {name: dict(values) for name, values in providers.items()}
    for section, values in changes.items():
        if isinstance(values, dict) and section in ("providers", "roles"):
            table = raw.setdefault(section, {})
            for name, fields in values.items():
                table.setdefault(name, {}).update(fields)
        elif isinstance(values, dict):
            raw.setdefault(section, {}).update(values)
        else:
            raw[section] = values
    new = config_from_dict(raw)
    new.source_path = cfg.source_path
    return new


def save_config(cfg: MentorConfig, path: Path | None = None) -> Path:
    """Write ``cfg`` (only non-default values), keeping the previous file as ``.bak``."""
    target = path or cfg.source_path or default_config_path()
    text = SAVED_HEADER + "\n" + dump_toml(config_to_dict(cfg))
    config_from_dict(tomllib.loads(text))  # never write a file that would not load back
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        shutil.copy2(target, target.with_name(target.name + ".bak"))
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, target)
    cfg.source_path = target
    return target
