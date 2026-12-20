"""Configuration for the voice mentor.

The file lives at ``<data dir>/mentor.toml`` (default ``~/.civ6-mcp/mentor.toml``).
Every key is optional: anything missing keeps the default defined here.
Secrets never go in the file; they come from an environment variable or the
Windows Credential Manager (via ``keyring``).
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from civ_mcp.sources.paths import get_data_dir

log = logging.getLogger(__name__)

CONFIG_FILENAME = "mentor.toml"
KEYRING_SERVICE = "civ6-mentor"

PROVIDER_KINDS = ("openai", "openai_chat", "qodercn", "agy")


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
    engine: str = "sensevoice"  # sensevoice | openai
    fallback: str = "openai"
    sensevoice_dir: str = ""
    num_threads: int = 2
    language: str = "zh"
    openai_model: str = "gpt-transcribe"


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
    local_player: str = ""
    scope: str = "fair"
    use_tuner: bool = False
    poll_ms: int = 200


@dataclass
class CoachConfig:
    turn_briefing: bool = True
    teaching_level: str = "normal"  # off | light | normal | intense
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


@dataclass
class PanelConfig:
    auto_start: bool = True  # the control panel starts the mentor as soon as it opens


@dataclass
class ProviderConfig:
    kind: str = "openai"
    api_key_env: str = ""
    keyring_user: str = ""
    base_url: str = ""
    proxy: str = ""
    cli: str = ""
    extra_args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    keep_warm: bool = (
        True  # CLI providers: keep one process started ahead of the next question
    )


@dataclass
class RoleConfig:
    chain: list[str] = field(default_factory=list)
    reasoning_effort: str = ""
    service_tier: str = ""
    max_output_tokens: int = 400
    temperature: float | None = None
    enabled: bool = True
    timeout_s: float = 30.0


def _default_providers() -> dict[str, ProviderConfig]:
    return {
        "openai": ProviderConfig(
            kind="openai", api_key_env="OPENAI_API_KEY", keyring_user="openai"
        ),
        "qodercn": ProviderConfig(kind="qodercn", cli=""),
        "agy": ProviderConfig(kind="agy", cli="agy"),
    }


def _default_roles() -> dict[str, RoleConfig]:
    return {
        "fast": RoleConfig(
            # Backup when OpenAI has no key or fails: Qoder CN's DeepSeek-Flash with thinking off
            # starts answering in ~1.4 s once its spare process is warm (measured 2026-12-20).
            chain=["openai:gpt-6-luna", "qodercn:DeepSeek-Flash"],
            reasoning_effort="none",
            max_output_tokens=350,
            timeout_s=20.0,
        ),
        "strategist": RoleConfig(
            chain=["agy:gemini-4-neon-high", "qodercn", "openai:gpt-6.1-terra"],
            reasoning_effort="low",
            max_output_tokens=1200,
            timeout_s=180.0,
        ),
    }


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
    providers: dict[str, ProviderConfig] = field(default_factory=_default_providers)
    roles: dict[str, RoleConfig] = field(default_factory=_default_roles)
    data_dir: Path = field(default_factory=lambda: get_data_dir() / "mentor")
    source_path: Path | None = None

    @property
    def models_dir(self) -> Path:
        return self.data_dir / "models"

    @property
    def sensevoice_dir(self) -> Path:
        return (
            Path(self.stt.sensevoice_dir)
            if self.stt.sensevoice_dir
            else self.models_dir / "sensevoice"
        )

    @property
    def trace_path(self) -> Path:
        return self.data_dir / "trace.jsonl"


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
        setattr(target, key, _coerce(current, value, f"{where}.{key}"))


_SECTIONS = ("hotkey", "audio", "stt", "tts", "vision", "game", "coach", "hud", "panel")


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
        if provider.kind not in PROVIDER_KINDS:
            raise ValueError(
                f"providers.{name}.kind must be one of {', '.join(PROVIDER_KINDS)}"
            )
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
    if cfg.stt.engine not in ("sensevoice", "openai"):
        raise ValueError("stt.engine must be sensevoice or openai")
    if cfg.tts.engine not in ("edge", "sapi"):
        raise ValueError("tts.engine must be edge or sapi")
    if cfg.coach.teaching_level not in ("off", "light", "normal", "intense"):
        raise ValueError("coach.teaching_level must be off, light, normal or intense")
    for role_name, role in cfg.roles.items():
        for item in role.chain:
            provider = item.split(":", 1)[0]
            if provider not in cfg.providers:
                raise ValueError(
                    f"roles.{role_name}.chain uses unknown provider {provider!r}"
                )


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


def get_secret(cfg: MentorConfig, provider_name: str) -> str | None:
    """API key for a provider: environment variable first, then keyring."""
    provider = cfg.providers.get(provider_name)
    if provider is None:
        return None
    if provider.api_key_env:
        value = os.environ.get(provider.api_key_env, "").strip()
        if value:
            return value
    user = provider.keyring_user or provider_name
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

[hotkey]
push_to_talk = ["ralt", "xbutton2"]  # 任一组合按住即说话；可写 "ctrl+space"、"f8"、"xbutton1"
mode = "push_to_talk"                # push_to_talk 按住说话；call 通话模式（后续阶段）

[audio]
input_device = ""      # 空 = 系统默认；也可填设备名的一部分
output_device = ""
preroll_ms = 300       # 按键前预留的录音，防止吞掉第一个字
mic_always_on = true   # 关掉后没有预留录音

[stt]
engine = "sensevoice"  # sensevoice（本地，免费）| openai
fallback = "openai"    # 主引擎出错时的备选；"" 表示不用
sensevoice_dir = ""    # 空 = <数据目录>/mentor/models/sensevoice
num_threads = 2
openai_model = "gpt-transcribe"

[tts]
engine = "edge"        # edge（免费，联网）| sapi（Windows 自带，离线）
fallback = "sapi"
edge_voice = "zh-CN-XiaoxiaoNeural"
edge_rate = "+10%"
edge_proxy = ""        # edge-tts 一般直连即可

[vision]
on_keypress = true     # 按下说话键时截一张游戏画面一起发给模型
max_edge = 1280
detail = "auto"

[game]
logs_dir = ""          # 空 = 自动（%LOCALAPPDATA%\\Firaxis Games\\Sid Meier's Civilization VI\\Logs）
local_player = ""      # 多人局里你的昵称或文明；空 = 自动识别
scope = "fair"         # fair = 只用你自己界面能看到的信息
use_tuner = false      # 单机练习时可开；联机里 FireTuner 不可用

[coach]
turn_briefing = true
teaching_level = "normal"   # off | light | normal | intense
max_proactive_per_turn = 2

[hud]
enabled = true
font_size = 18

[panel]
auto_start = true      # 打开控制面板（CivMentor.exe）时自动启动导师

[providers.openai]
kind = "openai"
api_key_env = "OPENAI_API_KEY"   # 或用 civ-mentor set-key openai 存进凭据管理器
base_url = ""
proxy = ""                        # 例如 "http://127.0.0.1:7890"

[providers.qodercn]
kind = "qodercn"
cli = ""                          # 留空自动找 qoderclicn（civ-mentor tools qoder 可安装）；
                                  # 注意 PATH 里的 qodercn 通常是 IDE 启动器，不能用
keep_warm = true                  # 导师运行时预先开好一个进程：回答约 1 秒出字，否则要等约 15 秒

[providers.agy]
kind = "agy"
cli = "agy"
proxy = ""

[roles.fast]
chain = ["openai:gpt-6-luna", "qodercn:DeepSeek-Flash"]  # 没有 OpenAI key 或它出错时用 Qoder
                                  # Qoder 可选模型：qoderclicn --list-models（如 Qwen3.8-Flash 更省额度）
reasoning_effort = "none"
service_tier = ""                 # 填 "fast" 首字更快，价格翻倍
max_output_tokens = 350

[roles.strategist]
chain = ["agy:gemini-4-neon-high", "qodercn", "openai:gpt-6.1-terra"]
reasoning_effort = "low"
max_output_tokens = 1200
enabled = true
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
            out[f.name] = value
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
            else dataclasses.asdict(current)
        )
        if values:
            raw[section] = values
    for table, defaults in (("providers", default.providers), ("roles", default.roles)):
        entries: dict[str, Any] = {}
        for name, item in getattr(cfg, table).items():
            base = defaults.get(name)
            values = (
                dataclasses.asdict(item)
                if base is None or not only_changes
                else _diff_dataclass(item, base)
            )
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
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        return (
            "{ "
            + ", ".join(
                f"{_toml_key(str(k))} = {_toml_value(v)}" for k, v in value.items()
            )
            + " }"
        )
    raise TypeError(f"cannot write {type(value).__name__} to TOML")


def dump_toml(raw: dict[str, Any]) -> str:
    """Minimal TOML writer for the config's shapes (scalars, string lists, string tables)."""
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


def merge_settings(cfg: MentorConfig, changes: dict[str, Any]) -> MentorConfig:
    """A new, validated config: ``cfg`` with ``changes`` ({section: {key: value}}) applied."""
    raw = config_to_dict(cfg)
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
