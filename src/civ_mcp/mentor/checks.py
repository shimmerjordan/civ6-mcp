"""Health checks shared by ``civ-mentor doctor`` and the control panel.

Each check says what it found and, when something is missing, which fix the
control panel can run for it (``fix``), so the panel can offer a button
instead of a command to type.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from civ_mcp.mentor.config import MentorConfig, get_secret, secret_source

log = logging.getLogger(__name__)

GAME_FOLDER = "Sid Meier's Civilization VI"
STEAM_APP_ID = "289070"

# Fix actions the control panel knows how to run.
FIX_SET_KEY = "set_key"
FIX_INSTALL_QODER = "install_qoder"
FIX_QODER_LOGIN = "qoder_login"
FIX_DOWNLOAD_MODEL = "download_model"
FIX_INSTALL_MOD = "install_mod"
FIX_PICK_AUDIO = "pick_audio"
FIX_SOUND_SETTINGS = "sound_settings"
FIX_INSTALL_DEPS = "install_deps"


@dataclass
class Check:
    group: str
    key: str
    status: str  # ok | warn | fail | info
    title: str
    detail: str = ""
    fix: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


ICONS = {"ok": "✔", "warn": "!", "fail": "✘", "info": "·"}


# ---------------------------------------------------------------------------
# Locating things
# ---------------------------------------------------------------------------


def steam_libraries() -> list[Path]:
    """Steam library folders, from the registry and ``libraryfolders.vdf``."""
    roots: list[Path] = []
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            roots.append(Path(str(winreg.QueryValueEx(key, "SteamPath")[0])))
    except Exception:
        pass
    for env in ("ProgramFiles(x86)", "ProgramFiles"):
        if os.environ.get(env):
            roots.append(Path(os.environ[env]) / "Steam")
    libs: list[Path] = []
    for root in roots:
        vdf = root / "steamapps" / "libraryfolders.vdf"
        if vdf.is_file():
            text = vdf.read_text(encoding="utf-8", errors="replace")
            libs += [
                Path(m.group(1).replace("\\\\", "\\"))
                for m in re.finditer(r'"path"\s+"([^"]+)"', text)
            ]
        libs.append(root)
    seen: set[str] = set()
    unique: list[Path] = []
    for lib in libs:
        norm = os.path.normcase(os.path.normpath(str(lib)))
        if norm not in seen:
            seen.add(norm)
            unique.append(lib)
    return unique


def find_game_install() -> Path | None:
    for lib in steam_libraries():
        path = lib / "steamapps" / "common" / GAME_FOLDER
        if (path / "Base").is_dir():
            return path
    return None


def game_docs_dir() -> Path:
    """``Documents\\My Games\\Sid Meier's Civilization VI`` (created on the game's first start)."""
    from civ_mcp.sources.paths import get_mods_dir

    return get_mods_dir().parent


def qoder_logged_in(cfg: MentorConfig | None = None) -> bool:
    """True when the Qoder CN CLI has a stored login or a personal access token is configured."""
    if os.environ.get("QODERCN_PERSONAL_ACCESS_TOKEN", "").strip():
        return True
    if cfg is not None and "qodercn" in cfg.providers and get_secret(cfg, "qodercn"):
        return True
    user = Path.home() / ".qoder-cn" / ".auth" / "user"
    return user.is_file() and user.stat().st_size > 0


def _uses(cfg: MentorConfig, provider: str) -> bool:
    if provider == cfg.stt.provider and "openai" in (cfg.stt.engine, cfg.stt.fallback):
        return True
    return any(
        entry.provider == provider
        for role in cfg.roles.values()
        if role.enabled
        for entry in role.chain
    )


# ---------------------------------------------------------------------------
# The checks
# ---------------------------------------------------------------------------


def model_checks(cfg: MentorConfig) -> list[Check]:
    from civ_mcp.mentor import app
    from civ_mcp.mentor.llm.cli_backend import resolve_agy_cli, resolve_qoder_cli

    out: list[Check] = []
    g = "模型"
    for name, p in cfg.providers.items():
        if not _uses(cfg, name) and p.kind != "qodercn":
            continue
        if p.kind in ("openai", "openai_chat"):
            source = secret_source(cfg, name)
            shown = cfg.provider_label(name)
            if source:
                where = "环境变量" if source == "env" else "Windows 凭据管理器"
                out.append(
                    Check(
                        g,
                        f"key:{name}",
                        "ok",
                        f"{shown} API key 已配置",
                        f"来自{where}",
                    )
                )
            else:
                out.append(
                    Check(
                        g,
                        f"key:{name}",
                        "warn",
                        f"没有 {shown} API key",
                        "用到它的阶段会改用备用模型；在“模型”页填写",
                        FIX_SET_KEY,
                    )
                )
        elif p.kind == "qodercn":
            exe, reason = resolve_qoder_cli(
                p.cli, [cfg.qoder_dir, cfg.legacy_tool_dirs["qoder"]]
            )
            if exe is None:
                out.append(
                    Check(
                        g,
                        "qoder_cli",
                        "fail",
                        "没有 Qoder CN 命令行",
                        reason,
                        FIX_INSTALL_QODER,
                    )
                )
                continue
            out.append(Check(g, "qoder_cli", "ok", "Qoder CN 命令行已安装", exe))
            if qoder_logged_in(cfg):
                out.append(Check(g, "qoder_login", "ok", "Qoder CN 已登录"))
            else:
                out.append(
                    Check(
                        g,
                        "qoder_login",
                        "fail",
                        "Qoder CN 还没登录",
                        "点“登录 Qoder”，在打开的浏览器里登录",
                        FIX_QODER_LOGIN,
                    )
                )
        elif p.kind == "agy":
            exe, _ = resolve_agy_cli(p.cli)
            if exe:
                out.append(
                    Check(
                        g,
                        "agy",
                        "ok",
                        "Antigravity（agy）已安装",
                        f"{exe}（对接还没在真机验证）",
                    )
                )
            else:
                out.append(
                    Check(
                        g,
                        "agy",
                        "info",
                        "Antigravity（agy）未安装",
                        "可选：用 Google AI Pro 额度做深度分析",
                    )
                )
    notes: list[str] = []
    routers = app.build_routers(cfg, {}, notes)
    for role, label in app.ROLE_LABELS.items():
        router = routers.get(role)
        if router is None:
            out.append(Check(g, f"role:{role}", "info", f"{label}：已关闭"))
            continue
        if role == "briefing" and router is routers.get("fast"):
            out.append(Check(g, f"role:{role}", "ok", f"{label}：同快速回答"))
            continue
        names = router.describe()
        if names:
            out.append(
                Check(
                    g,
                    f"role:{role}",
                    "ok",
                    f"{label}：{names[0]}",
                    "备用：" + "、".join(names[1:]) if len(names) > 1 else "",
                )
            )
        else:
            status = "fail" if role == "fast" else "warn"
            out.append(
                Check(
                    g,
                    f"role:{role}",
                    status,
                    f"{label}：没有可用的模型",
                    "；".join(router.unavailable.values()),
                )
            )
    return out


def deps_check() -> Check | None:
    """The Python packages of the voice mentor; None when all are there."""
    from civ_mcp.mentor import deps

    missing = deps.missing_modules()
    if not missing:
        return None
    packages = "、".join(package for _, package, _ in missing)
    uses = "、".join(dict.fromkeys(use for _, _, use in missing))
    return Check(
        "语音",
        "deps",
        "fail",
        f"缺少 Python 组件：{packages}",
        f"{uses}用不了；{deps.install_hint()}",
        FIX_INSTALL_DEPS if deps.install_command() is not None else "",
    )


def audio_checks(cfg: MentorConfig) -> list[Check]:
    """The microphone and speaker the mentor will use: Windows' defaults unless the settings name one."""
    from civ_mcp.mentor import deps
    from civ_mcp.mentor.audio import devices

    g = "语音"
    out: list[Check] = []
    try:
        with devices.PORTAUDIO_LOCK:
            devices.sync_portaudio()
            for kind, wanted, label in (
                ("input", cfg.audio.input_device, "麦克风"),
                ("output", cfg.audio.output_device, "扬声器"),
            ):
                index, note = devices.pick_device(wanted, kind)
                name = devices.device_name(index, kind)
                if not name:
                    out.append(
                        Check(
                            g,
                            f"audio:{kind}",
                            "fail",
                            f"没有可用的{label}",
                            f"在 Windows 声音设置里接入或启用一个{label}，导师会自动用上",
                            FIX_SOUND_SETTINGS,
                        )
                    )
                elif note:
                    out.append(
                        Check(
                            g,
                            f"audio:{kind}",
                            "warn",
                            f"{label}：{name}",
                            note,
                            FIX_PICK_AUDIO,
                        )
                    )
                else:
                    out.append(
                        Check(
                            g,
                            f"audio:{kind}",
                            "ok",
                            f"{label}：{name}",
                            "设置里指定的设备"
                            if index is not None
                            else "跟随 Windows 默认设备，在 Windows 里换了导师会跟着换",
                        )
                    )
    except Exception as exc:
        out.append(
            Check(
                g,
                "audio",
                "fail",
                "读取声音设备出错",
                deps.explain(exc)[:200],
                FIX_INSTALL_DEPS
                if isinstance(exc, ModuleNotFoundError)
                and deps.install_command() is not None
                else FIX_SOUND_SETTINGS,
            )
        )
    return out


def voice_checks(cfg: MentorConfig, *, online: bool = False) -> list[Check]:
    from civ_mcp.mentor import deps
    from civ_mcp.mentor.stt.sensevoice import find_model_files

    out: list[Check] = []
    g = "语音"
    missing_deps = deps_check()
    if missing_deps is not None:
        out.append(missing_deps)
    engines = [e for e in dict.fromkeys([cfg.stt.engine, cfg.stt.fallback]) if e]
    if "sensevoice" in engines:
        model = find_model_files(cfg.sensevoice_dir)
        if model:
            out.append(
                Check(
                    g,
                    "sensevoice",
                    "ok",
                    "本地语音识别模型已就绪",
                    str(model[0].parent),
                )
            )
        else:
            status = "fail" if cfg.stt.engine == "sensevoice" else "warn"
            out.append(
                Check(
                    g,
                    "sensevoice",
                    status,
                    "还没下载本地语音识别模型",
                    "约 230 MB，下载一次即可",
                    FIX_DOWNLOAD_MODEL,
                )
            )
    if "openai" in engines and not get_secret(cfg, cfg.stt.provider):
        status = "fail" if cfg.stt.engine == "openai" else "info"
        out.append(
            Check(
                g,
                "stt_openai",
                status,
                f"云端语音识别不可用（没有 {cfg.provider_label(cfg.stt.provider)} 的 key）",
                "",
                FIX_SET_KEY if status == "fail" else "",
            )
        )
    if deps.has_module("sounddevice"):  # else the components check says what to do
        out.extend(audio_checks(cfg))
    from civ_mcp.mentor.audio.hotkey import describe_combo

    out.append(
        Check(
            g,
            "hotkey",
            "info",
            "按住说话键："
            + " 或 ".join(describe_combo(k) for k in cfg.hotkey.push_to_talk),
        )
    )
    if online:
        from civ_mcp.mentor import app

        notes: list[str] = []
        tts = app.build_tts(cfg, notes)
        if tts is None:
            out.append(Check(g, "tts", "fail", "没有可用的语音合成", "；".join(notes)))
        else:
            t0 = time.perf_counter()
            try:
                pcm = asyncio.run(tts.synthesize("你好，我是你的文明6导师。"))
                out.append(
                    Check(
                        g,
                        "tts",
                        "ok",
                        f"语音合成正常（{tts.last_engine}）",
                        f"{len(pcm) / 48000:.1f} 秒音频，用时 {time.perf_counter() - t0:.2f} 秒",
                    )
                )
            except Exception as exc:
                out.append(Check(g, "tts", "fail", "语音合成失败", str(exc)[:200]))
    return out


def game_checks(cfg: MentorConfig) -> list[Check]:
    from civ_mcp.mentor import app
    from civ_mcp.mentor.game import capture, observer_mod
    from civ_mcp.sources.paths import get_mods_dir

    out: list[Check] = []
    g = "游戏"
    install = find_game_install()
    if install:
        expansion = (install / "DLC" / "Expansion2").is_dir()
        out.append(
            Check(
                g,
                "game",
                "ok",
                "找到文明6",
                f"{install}{'（含风云变幻）' if expansion else ''}",
            )
        )
    else:
        out.append(
            Check(
                g,
                "game",
                "warn",
                "没在 Steam 库里找到文明6",
                "装在别处也没关系，只要游戏能运行",
            )
        )
    docs = game_docs_dir()
    if docs.is_dir() and (docs / "AppOptions.txt").exists():
        out.append(Check(g, "game_docs", "ok", "游戏设置文件夹已就绪", str(docs)))
    else:
        out.append(
            Check(
                g,
                "game_docs",
                "warn",
                "游戏还没启动过",
                "第一次启动游戏后才会生成日志和设置文件；Mod 可以提前装好",
            )
        )
    ldir = app.logs_dir(cfg)
    lua_log = ldir / "Lua.log"
    net_log = ldir / "net_message_debug.log"
    out.append(
        Check(
            g,
            "lua_log",
            "ok" if lua_log.exists() else "info",
            "Lua.log 已出现" if lua_log.exists() else "还没有 Lua.log",
            "进一次对局后出现" if not lua_log.exists() else str(lua_log),
        )
    )
    out.append(
        Check(
            g,
            "net_log",
            "ok" if net_log.exists() else "info",
            "联机日志已出现" if net_log.exists() else "还没有联机日志",
            "联机对局后出现；不装 Mod 时靠它掌握回合" if not net_log.exists() else "",
        )
    )
    win = capture.detect_window()
    if win.found:
        status = "warn" if win.mode == "exclusive" else "ok"
        detail = (
            "独占全屏下只有语音，没有字幕和截图；建议改成无边框"
            if win.mode == "exclusive"
            else f"{win.w}x{win.h}"
        )
        out.append(Check(g, "window", status, f"游戏窗口：{win.label()}", detail))
    else:
        hint = {"0": "窗口", "1": "独占全屏", "2": "无边框"}.get(win.app_option, "")
        out.append(
            Check(
                g,
                "window",
                "info",
                "游戏没有在运行",
                f"设置里是{hint}模式" if hint else "",
            )
        )

    gm = "观察Mod"
    installed = get_mods_dir() / observer_mod.MOD_FOLDER
    want = observer_mod.expected_fingerprint()
    have = observer_mod.installed_fingerprint(installed)
    if have is None:
        out.append(
            Check(gm, "mod", "fail", "观察 Mod 未安装", str(installed), FIX_INSTALL_MOD)
        )
    elif have == want:
        out.append(
            Check(
                gm,
                "mod",
                "ok",
                f"观察 Mod 已安装（指纹 {have}）",
                "联机时房主和朋友的指纹要一致",
            )
        )
    else:
        out.append(
            Check(
                gm,
                "mod",
                "warn",
                "观察 Mod 不是当前版本",
                f"已装 {have}，当前 {want}；更新后让朋友也换成同一份",
                FIX_INSTALL_MOD,
            )
        )
    if lua_log.exists():
        from civ_mcp.mentor.game.store import GameStore
        from civ_mcp.mentor.game.tailer import FileTailer

        store = GameStore()
        tail = FileTailer(lua_log)
        for _ in range(50):
            lines = tail.poll()
            if not lines:
                break
            store.ingest_lua_lines(lines)
        if store.heartbeat_at:
            age = time.time() - store.heartbeat_at
            out.append(
                Check(
                    gm,
                    "heartbeat",
                    "ok" if age < 30 else "info",
                    f"最近一次 Mod 心跳：{age:.0f} 秒前",
                    f"第{store.heartbeat.get('turn')}回合",
                )
            )
        else:
            out.append(
                Check(
                    gm,
                    "heartbeat",
                    "info",
                    "Lua.log 里还没有 Mod 的输出",
                    "进入对局、并在“附加内容”里启用 Mod 后才会有",
                )
            )
    return out


def run_checks(cfg: MentorConfig, *, online: bool = False) -> list[Check]:
    out: list[Check] = []
    for fn in (model_checks, lambda c: voice_checks(c, online=online), game_checks):
        try:
            out += fn(cfg)
        except Exception as exc:  # one broken area must not hide the others
            log.exception("check failed")
            out.append(Check("其他", "error", "fail", "检查出错", str(exc)[:300]))
    return out


def format_checks(checks: list[Check]) -> str:
    lines: list[str] = []
    group = None
    for c in checks:
        if c.group != group:
            group = c.group
            lines.append(f"\n{group}")
        lines.append(
            f"  {ICONS.get(c.status, '·')} {c.title}"
            + (f"：{c.detail}" if c.detail else "")
        )
    return "\n".join(lines).lstrip("\n")
