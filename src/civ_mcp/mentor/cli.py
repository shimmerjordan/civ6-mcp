"""``civ-mentor``: the voice mentor's command line.

civ-mentor gui                  the control panel (CivMentor.exe opens it directly)
civ-mentor init-config          write mentor.toml with commented defaults
civ-mentor set-key NAME         store a provider's API key in Windows Credential Manager
civ-mentor doctor               check keys, tools, audio, models, game logs, mod
civ-mentor models sensevoice    download the local speech-recognition model
civ-mentor tools qoder          fetch the Qoder CN agent CLI (qoderclicn)
civ-mentor devices              list audio devices
civ-mentor say TEXT             speak a sentence (tests text-to-speech)
civ-mentor ask QUESTION         one question with the current game data
civ-mentor status               what the mentor currently knows about the game
civ-mentor run                  push-to-talk mentor (Ctrl+C to quit)
civ-mentor bench                measure speech and model latency
civ-mentor mod build|install|status   the read-only observer mod
civ-mentor mcp                  the civ6 MCP server over stdio (for the agy advisor)
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import logging
import os
import sys
import time
from pathlib import Path

from civ_mcp.mentor.config import (
    default_config_path,
    keyring_user,
    load_config,
    set_secret,
    write_default_config,
)


def _print(text: str = "") -> None:
    print(text, flush=True)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_init_config(args: argparse.Namespace) -> int:
    path = Path(args.config) if args.config else default_config_path()
    try:
        written = write_default_config(path, force=args.force)
    except FileExistsError:
        _print(f"{path} 已存在（加 --force 覆盖）")
        return 1
    _print(f"已写入 {written}")
    return 0


def cmd_set_key(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.config) if args.config else None)
    if args.provider not in cfg.providers:
        _print(f"未知的 provider：{args.provider}（可选：{', '.join(cfg.providers)}）")
        return 1
    secret = getpass.getpass(f"{args.provider} 的 key（输入不显示）：").strip()
    if not secret:
        _print("没有输入，未保存")
        return 1
    set_secret(args.provider, secret, keyring_user(cfg, args.provider))
    _print("已保存到 Windows 凭据管理器")
    return 0


def cmd_devices(args: argparse.Namespace) -> int:
    from civ_mcp.mentor.audio.devices import list_devices

    for d in list_devices():
        _print(
            f"[{d['index']}] {d['name']}  输入{d['inputs']} 输出{d['outputs']}  {d['hostapi']}"
        )
    return 0


def _print_progress(message: str, fraction: float | None = None) -> None:
    pct = f"{fraction * 100:3.0f}% " if fraction is not None else ""
    print(
        f"\r  {pct}{message}".ljust(70),
        end="\n" if fraction in (None, 1.0) else "",
        flush=True,
    )


def cmd_models(args: argparse.Namespace) -> int:
    from civ_mcp.mentor.setup_tasks import download_sensevoice
    from civ_mcp.mentor.stt.sensevoice import SenseVoiceSTT

    cfg = load_config(Path(args.config) if args.config else None)
    try:
        target = download_sensevoice(
            cfg,
            target=Path(args.dir) if args.dir else None,
            mirror=args.mirror or "",
            proxy=args.proxy,
            force=args.force,
            progress=_print_progress,
        )
    except Exception as exc:
        _print(
            f"\n{exc}\n可以用 --mirror https://hf-mirror.com 换镜像，或 --proxy 走代理"
        )
        return 1
    stt = SenseVoiceSTT(
        target, num_threads=cfg.stt.num_threads, language=cfg.stt.language
    )
    t0 = time.perf_counter()
    stt.warmup()
    _print(f"模型已就绪：{target}（加载 {time.perf_counter() - t0:.1f} 秒）")
    return 0


def cmd_tools(args: argparse.Namespace) -> int:
    """Fetch the Qoder CN agent CLI from the official SDK wheel on PyPI."""
    from civ_mcp.mentor.setup_tasks import install_qoder_cli

    cfg = load_config(Path(args.config) if args.config else None)
    try:
        install_qoder_cli(
            cfg, index=args.index or "", proxy=args.proxy, progress=_print_progress
        )
    except Exception as exc:
        _print(f"\n安装失败：{exc}")
        return 1
    _print(
        "登录：运行 qoderclicn login（或控制面板“组件”页的“登录 Qoder”），也可以用个人访问令牌：civ-mentor set-key qodercn"
    )
    return 0


FIX_HINTS = {
    "set_key": "在控制面板“模型”页填写，或 civ-mentor set-key <接口名>",
    "install_qoder": "civ-mentor tools qoder",
    "qoder_login": "运行 qoderclicn login（或控制面板“组件”页的登录按钮）",
    "download_model": "civ-mentor models sensevoice",
    "install_mod": "civ-mentor mod install",
    "pick_audio": "在 mentor.toml 的 [audio] 里改设备名，或留空跟随 Windows 默认设备",
    "sound_settings": "在 Windows 声音设置里选默认的麦克风和扬声器",
    "install_deps": "uv sync --inexact --extra gui --extra mentor（或重新双击 CivMentor.bat）",
}


def cmd_doctor(args: argparse.Namespace) -> int:
    from civ_mcp.mentor.checks import ICONS, run_checks

    cfg = load_config(Path(args.config) if args.config else None)
    _print(f"配置：{cfg.source_path or '（没有 mentor.toml，使用默认值）'}")
    _print(f"数据目录：{cfg.data_dir}")
    group = None
    for c in run_checks(cfg, online=args.online):
        if c.group != group:
            group = c.group
            _print(f"\n{group}")
        _print(
            f"  {ICONS.get(c.status, '·')} {c.title}"
            + (f"：{c.detail}" if c.detail else "")
        )
        if c.fix and c.status in ("fail", "warn") and c.fix in FIX_HINTS:
            _print(f"      → {FIX_HINTS[c.fix]}")
    return 0


def cmd_say(args: argparse.Namespace) -> int:
    from civ_mcp.mentor import app
    from civ_mcp.mentor.audio.devices import pick_device
    from civ_mcp.mentor.audio.player import AudioPlayer

    cfg = load_config(Path(args.config) if args.config else None)
    notes: list[str] = []
    tts = app.build_tts(cfg, notes)
    if tts is None:
        _print("没有可用的语音合成：" + "；".join(notes))
        return 1
    device, note = pick_device(cfg.audio.output_device, "output")
    if note:
        _print(note)
    player = AudioPlayer(device=device, volume=cfg.tts.volume)
    player.start()

    async def go() -> None:
        t0 = time.perf_counter()
        pcm = await tts.synthesize(args.text)
        t1 = time.perf_counter()
        player.enqueue(pcm)
        await player.wait_idle()
        _print(
            f"{tts.last_engine}：合成 {t1 - t0:.2f} 秒，音频 {len(pcm) / 48000:.1f} 秒"
        )

    try:
        asyncio.run(go())
    finally:
        player.close()
    return 0


async def _prime_store(mentor, seconds: float = 0.0) -> None:
    """Read the logs up to now so one-shot commands see the current game."""
    deadline = time.monotonic() + seconds
    while True:
        events = await mentor.poll_game_once()
        caught_up = mentor.feeds is None or (
            mentor.feeds.lua.caught_up and mentor.feeds.net.caught_up
        )
        if caught_up and (time.monotonic() >= deadline or not events):
            return


def cmd_status(args: argparse.Namespace) -> int:
    from civ_mcp.mentor import app

    cfg = load_config(Path(args.config) if args.config else None)
    mentor = app.build_mentor(cfg, audio=False, hud=False)

    async def go() -> None:
        await _prime_store(mentor)
        _print(mentor.store.status_line())
        _print(f"解码统计：{mentor.store.decoder.stats()}")
        for name, err in mentor.store.errors.items():
            _print(f"  读取失败 {name}: {err[:200]}")
        if args.briefing:
            _print("")
            _print(await mentor.briefing.build(max_chars=cfg.coach.briefing_max_chars))

    asyncio.run(go())
    return 0


def cmd_ask(args: argparse.Namespace) -> int:
    from civ_mcp.mentor import app

    cfg = load_config(Path(args.config) if args.config else None)
    mentor = app.build_mentor(cfg, audio=not args.no_voice, hud=False, console=None)
    for n in mentor.parts.notes:
        _print(f"· {n}")
    printed = {"n": 0}

    def on_text(partial: str) -> None:
        print(partial[printed["n"] :], end="", flush=True)
        printed["n"] = len(partial)

    async def go() -> None:
        await _prime_store(mentor)
        t0 = time.perf_counter()
        answer = await mentor.answer(
            args.question,
            speak=not args.no_voice,
            force_image=args.image,
            on_text=on_text,
        )
        print()
        used = next(
            (
                r.last_backend
                for r in (mentor.parts.fast, mentor.parts.strategist)
                if r is not None and r.last_backend
            ),
            "",
        )
        _print(
            f"（{time.perf_counter() - t0:.1f} 秒，{used}）"
            if answer
            else "（没有回答）"
        )
        for router in (mentor.parts.fast, mentor.parts.strategist):
            if router is not None:
                await router.aclose()

    try:
        asyncio.run(go())
    finally:
        app.close_parts(mentor.parts)
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    from civ_mcp.mentor import app

    cfg = load_config(Path(args.config) if args.config else None)
    stamp = lambda: time.strftime("%H:%M:%S")  # noqa: E731
    mentor = app.build_mentor(
        cfg,
        audio=True,
        hud=not args.no_hud,
        console=lambda t: _print(f"[{stamp()}] {t}"),
    )
    parts = mentor.parts
    for n in parts.notes:
        _print(f"· {n}")
    if parts.mic is None or parts.stt is None:
        _print(
            "麦克风或语音识别不可用，无法按键提问（见上面的提示；civ-mentor doctor 查看详情）"
        )
        app.close_parts(parts)
        return 1
    from civ_mcp.mentor.audio.hotkey import describe_combo

    keys = " 或 ".join(describe_combo(k) for k in cfg.hotkey.push_to_talk)
    _print(
        f"导师已启动。按住 {keys} 说话，松开后回答；说话时再按一次会打断。Ctrl+C 退出。"
    )

    async def go() -> None:
        if hasattr(parts.stt, "warmup"):
            await asyncio.to_thread(parts.stt.warmup)
        await mentor.run()

    try:
        asyncio.run(go())
    except KeyboardInterrupt:
        _print("已退出")
    finally:
        app.close_parts(parts)
    return 0


def cmd_engine(args: argparse.Namespace) -> int:
    from civ_mcp.mentor.engine import run_engine

    code = run_engine(
        Path(args.config) if args.config else None,
        verbose=args.verbose,
        audio=not args.no_audio,
    )
    # The engine has closed everything it owns and told the panel "stopped".
    # Skip interpreter teardown: threads of native code (audio callbacks, the
    # speech model, the caption window's Tk) can crash it, and the panel would
    # report a crash at exit as the mentor failing.
    logging.shutdown()
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            with contextlib.suppress(OSError, ValueError):  # the panel closed the pipe
                stream.flush()
    os._exit(code)


def cmd_gui(args: argparse.Namespace) -> int:
    from civ_mcp.mentor.gui.app import main as gui_main

    return gui_main(
        config_path=Path(args.config) if args.config else None,
        screenshot=args.screenshot,
    )


def cmd_selftest(args: argparse.Namespace) -> int:
    """Load every native piece the app needs (checks a packaged build; plays and records nothing)."""
    import json

    results: dict[str, dict] = {}

    def probe(name: str, fn) -> None:
        t0 = time.perf_counter()
        try:
            value = fn()
            results[name] = {
                "ok": True,
                "value": value,
                "ms": round((time.perf_counter() - t0) * 1000),
            }
        except Exception as exc:  # report every failure, keep probing
            results[name] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:400]}

    def keyring_backend() -> str:
        import keyring

        backend = keyring.get_keyring()
        keyring.get_password(
            "civ6-mentor-selftest", "nobody"
        )  # raises when no usable backend
        return f"{type(backend).__module__}.{type(backend).__name__}"

    def dotnet() -> str:
        import clr  # noqa: F401  (pythonnet: loads the .NET runtime)
        import System

        return str(System.Environment.Version)

    def webview_platform() -> str:
        import webview  # noqa: F401
        from webview.platforms import winforms  # noqa: F401  (WebView2 assemblies from webview/lib)

        return "winforms ok"

    def static_files() -> list[str]:
        from civ_mcp.mentor.gui.app import STATIC_DIR

        return sorted(p.name for p in STATIC_DIR.iterdir())

    def terminal() -> str:
        """Run one command on a pseudo console, the way the agy advisor page does."""
        from civ_mcp.mentor.advisor.terminal import PtySession

        # The marker only appears once cmd expands the variable: the command text
        # (which the console may also show as the window title) never contains it.
        marker = "CIVMENTOR_PTY_OK"
        session = PtySession(
            ["cmd.exe", "/d", "/k", "echo", "CIVMENTOR_%CIVMENTOR_PROBE%"],
            env=dict(os.environ, CIVMENTOR_PROBE="PTY_OK"),
            rows=10,
            cols=80,
        )
        session.start()
        out = ""
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and marker not in out:
                chunk = session.read_chunk(4096)
                if chunk:
                    out += chunk
                else:
                    time.sleep(0.05)
        finally:
            session.close()
        if marker not in out:
            raise RuntimeError(f"no output from the pseudo console: {out[-200:]!r}")
        return "ok"

    def mcp_server() -> str:
        """Start the civ6 MCP server the way agy does and wait for its answer to initialize."""
        import queue
        import subprocess
        import threading

        from civ_mcp.mentor.advisor import agy

        proc = subprocess.Popen(
            agy.mcp_server_command("readonly"),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=agy.augmented_env(None),
            creationflags=0x08000000
            if sys.platform == "win32"
            else 0,  # no console window
        )
        lines: queue.Queue[bytes] = queue.Queue()

        def read() -> None:
            for line in proc.stdout:
                lines.put(line)
            lines.put(b"")

        threading.Thread(target=read, daemon=True).start()
        try:
            hello = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "civmentor-selftest", "version": "1"},
                },
            }
            proc.stdin.write((json.dumps(hello) + "\n").encode("utf-8"))
            proc.stdin.flush()
            deadline = time.monotonic() + 60
            while True:
                try:
                    line = lines.get(timeout=max(0.1, deadline - time.monotonic()))
                except queue.Empty:
                    raise RuntimeError("no answer within 60 s") from None
                if not line:
                    raise RuntimeError(f"the server exited ({proc.poll()})")
                reply = json.loads(line)
                if reply.get("id") == 1:
                    info = reply["result"]["serverInfo"]
                    return f"{info.get('name', '')} {info.get('version', '')}".strip()
        finally:
            proc.kill()
            proc.wait(10)

    def components() -> str:
        """The panel's missing-package check (find_spec) must see the bundled packages."""
        from civ_mcp.mentor import deps

        missing = [package for _, package, _ in deps.missing_modules()]
        if missing:
            raise RuntimeError("not found by find_spec: " + ", ".join(missing))
        return "all found"

    def sensevoice() -> str:
        from civ_mcp.mentor.stt.sensevoice import SenseVoiceSTT

        cfg = load_config(Path(args.config) if args.config else None)
        stt = SenseVoiceSTT(
            cfg.sensevoice_dir,
            num_threads=cfg.stt.num_threads,
            language=cfg.stt.language,
        )
        if not stt.available():
            return "model not downloaded (skipped)"
        stt.warmup()
        return "loaded"

    probe("frozen", lambda: bool(getattr(sys, "frozen", False)))
    probe("static", static_files)
    probe("keyring", keyring_backend)
    probe("sounddevice", lambda: __import__("sounddevice").get_portaudio_version()[1])
    probe("sherpa_onnx", lambda: __import__("sherpa_onnx").OfflineRecognizer.__name__)
    probe("miniaudio", lambda: __import__("miniaudio").__version__)
    probe("edge_tts", lambda: __import__("edge_tts").__name__)
    probe("openai", lambda: __import__("openai").__version__)
    probe("httpx", lambda: __import__("httpx").__version__)
    probe("certifi", lambda: __import__("certifi").where())
    probe("numpy", lambda: __import__("numpy").__version__)
    probe("pillow", lambda: __import__("PIL").__version__)
    probe("mss", lambda: __import__("mss").__name__)
    probe("tkinter", lambda: __import__("tkinter").TkVersion)
    probe("components", components)
    probe(
        "pywin32",
        lambda: [
            __import__(m).__name__
            for m in (
                "win32api",
                "win32job",
                "win32gui",
                "win32ui",
                "win32process",
                "pythoncom",
            )
        ],
    )
    probe("dotnet", dotnet)
    probe("webview", webview_platform)
    probe(
        "sapi_voices",
        lambda: (
            __import__("civ_mcp.mentor.tts.sapi", fromlist=["SapiTTS"])
            .SapiTTS("")
            .list_voices()[:4]
        ),
    )
    probe(
        "mod_fingerprint",
        lambda: __import__(
            "civ_mcp.mentor.game.observer_mod", fromlist=["x"]
        ).expected_fingerprint(),
    )
    probe("terminal", terminal)
    probe("mcp_server", mcp_server)
    if args.full:
        probe("sensevoice", sensevoice)
    text = json.dumps(results, ensure_ascii=False, indent=1)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    else:
        _print(text)
    return 0 if all(r["ok"] for r in results.values()) else 1


def cmd_bench(args: argparse.Namespace) -> int:
    from civ_mcp.mentor import app
    from civ_mcp.mentor.llm.base import ChatMessage

    cfg = load_config(Path(args.config) if args.config else None)
    notes: list[str] = []
    clients: dict = {}
    tts = app.build_tts(cfg, notes)
    fast = app.build_routers(cfg, clients, notes)["fast"]
    sentence = "先把学院建在山脚下，下回合就能拿到尤里卡。"

    async def go() -> None:
        if tts is not None:
            times = []
            for _ in range(args.n):
                t0 = time.perf_counter()
                await tts.synthesize(sentence)
                times.append((time.perf_counter() - t0) * 1000)
            _print(
                f"语音合成 {tts.last_engine}：{', '.join(f'{t:.0f}' for t in times)} 毫秒"
            )
        if fast is not None and fast.backends:
            times = []
            for _ in range(args.n):
                req = fast.request(
                    "用一句话回答。",
                    [ChatMessage("user", "文明6里学院区域的相邻加成来自哪些地形？")],
                )
                t0 = time.perf_counter()
                first = None
                async for _delta in fast.stream(req):
                    if first is None:
                        first = (time.perf_counter() - t0) * 1000
                times.append(first or 0)
            _print(
                f"快速模型首字 {fast.last_backend}：{', '.join(f'{t:.0f}' for t in times)} 毫秒"
            )
            await fast.aclose()
        else:
            _print("快速模型不可用：" + "；".join(notes))

    asyncio.run(go())
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    """The civ6 MCP server over stdio (what the agy advisor connects to)."""
    from civ_mcp.server import main as server_main

    sys.argv = ["civ-mcp"] + (["--profile", args.profile] if args.profile else [])
    server_main()
    return 0


def cmd_mod(args: argparse.Namespace) -> int:
    from civ_mcp.mentor.game import observer_mod as om
    from civ_mcp.sources.paths import get_mods_dir

    repo_default = Path(__file__).resolve().parents[3] / "mods" / om.MOD_FOLDER
    if args.mod_cmd == "build":
        out = Path(args.out) if args.out else repo_default
        report = om.build_mod(out)
        if not report.ok:
            _print("只读检查没通过，没有写入任何文件：")
            for issue in report.issues:
                _print(f"  {issue}")
            return 1
        _print(
            f"已生成 {out}（{len(report.queries)} 个查询，指纹 {report.fingerprint}）"
        )
        return 0
    if args.mod_cmd == "install":
        src = Path(args.src) if args.src else repo_default
        if not (src / om.MODINFO_NAME).exists():
            report = om.build_mod(src)
            if not report.ok:
                _print("只读检查没通过：" + "; ".join(str(i) for i in report.issues))
                return 1
        dest = om.install_mod(
            src, Path(args.mods_dir) if args.mods_dir else get_mods_dir()
        )
        _print(f"已安装到 {dest}（指纹 {om.installed_fingerprint(dest)}）")
        _print("联机时：房主在“附加内容”里启用它，朋友们安装同一份（指纹一致）。")
        return 0
    if args.mod_cmd == "status":
        dest = (
            Path(args.mods_dir) if args.mods_dir else get_mods_dir()
        ) / om.MOD_FOLDER
        _print(f"安装位置：{dest}")
        _print(f"已安装指纹：{om.installed_fingerprint(dest) or '未安装'}")
        _print(f"当前版本指纹：{om.expected_fingerprint()}")
        _print(
            f"仓库副本指纹：{om.installed_fingerprint(repo_default) or '没有（civ-mentor mod build）'}"
        )
        issues = om.lint_mod_sources()
        _print(
            f"只读检查：{'通过' if not issues else '未通过 ' + str(len(issues)) + ' 处'}"
        )
        return 0
    return 1


# ---------------------------------------------------------------------------


def make_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="civ-mentor", description="文明6 实时语音导师")
    p.add_argument("--config", help="mentor.toml 路径（默认在 civ6-mcp 数据目录）")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init-config", help="生成带注释的 mentor.toml")
    s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_init_config)

    s = sub.add_parser("set-key", help="把 API key 存进 Windows 凭据管理器")
    s.add_argument("provider")
    s.set_defaults(fn=cmd_set_key)

    s = sub.add_parser("doctor", help="检查配置、模型、音频和游戏数据")
    s.add_argument("--online", action="store_true", help="同时试一次语音合成")
    s.set_defaults(fn=cmd_doctor)

    s = sub.add_parser("devices", help="列出音频设备")
    s.set_defaults(fn=cmd_devices)

    s = sub.add_parser("models", help="下载本地模型")
    s.add_argument("which", choices=["sensevoice"])
    s.add_argument("--dir")
    s.add_argument("--mirror", help="Hugging Face 镜像，例如 https://hf-mirror.com")
    s.add_argument("--proxy", default="")
    s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_models)

    s = sub.add_parser("tools", help="安装命令行工具")
    s.add_argument("which", choices=["qoder"])
    s.add_argument("--index", help="PyPI 地址（默认 https://pypi.org）")
    s.add_argument("--proxy", default="")
    s.set_defaults(fn=cmd_tools)

    s = sub.add_parser("say", help="朗读一句话")
    s.add_argument("text")
    s.set_defaults(fn=cmd_say)

    s = sub.add_parser("ask", help="用当前对局数据问一个问题")
    s.add_argument("question")
    s.add_argument("--no-voice", action="store_true", help="只打字回答，不朗读")
    img = s.add_mutually_exclusive_group()
    img.add_argument(
        "--image", dest="image", action="store_true", default=None, help="附上游戏截图"
    )
    img.add_argument("--no-image", dest="image", action="store_false", help="不附截图")
    s.set_defaults(fn=cmd_ask)

    s = sub.add_parser("status", help="导师目前读到的对局状态")
    s.add_argument("--briefing", action="store_true", help="打印发给模型的完整数据")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("run", help="启动按键说话的实时导师")
    s.add_argument("--no-hud", action="store_true", help="不显示字幕")
    s.set_defaults(fn=cmd_run)

    s = sub.add_parser(
        "gui", help="打开控制面板（导师、模型、agy 顾问、Mod、组件、自检）"
    )
    s.add_argument(
        "--screenshot", help=argparse.SUPPRESS
    )  # test hook: save the window to this PNG and quit
    s.set_defaults(fn=cmd_gui)

    s = sub.add_parser("engine", help=argparse.SUPPRESS)  # started by the control panel
    s.add_argument(
        "--no-audio", action="store_true", help=argparse.SUPPRESS
    )  # tests: no microphone or speaker
    s.set_defaults(fn=cmd_engine)

    s = sub.add_parser("selftest", help=argparse.SUPPRESS)  # checks a packaged build
    s.add_argument("--out", help="write the JSON report here")
    s.add_argument(
        "--full", action="store_true", help="also load the speech recognition model"
    )
    s.set_defaults(fn=cmd_selftest)

    s = sub.add_parser("bench", help="测语音合成和模型延迟")
    s.add_argument("-n", type=int, default=3)
    s.set_defaults(fn=cmd_bench)

    s = sub.add_parser("mcp", help="以 stdio 方式运行 civ6 MCP 服务（给 agy 顾问用）")
    s.add_argument("--profile", choices=["full", "readonly", "compact"])
    s.set_defaults(fn=cmd_mcp)

    s = sub.add_parser("mod", help="只读观察者 Mod")
    s.add_argument("mod_cmd", choices=["build", "install", "status"])
    s.add_argument("--out", help="build 的输出目录（默认仓库 mods/ 下）")
    s.add_argument("--src", help="install 的来源目录")
    s.add_argument("--mods-dir", help="文明6 Mods 目录（默认自动查找）")
    s.set_defaults(fn=cmd_mod)
    return p


def _ensure_stdio() -> None:
    """Windowed builds (pythonw, the .exe) start without stdout/stderr; give them a log file."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        from civ_mcp.sources.paths import get_data_dir

        log_path = get_data_dir() / "mentor" / "gui-console.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(log_path, "a", encoding="utf-8", buffering=1)  # noqa: SIM115
    except OSError:
        import os

        fh = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    if sys.stdout is None:
        sys.stdout = fh
    if sys.stderr is None:
        sys.stderr = fh


def _subcommand(argv: list[str]) -> str | None:
    """The subcommand in ``argv``, skipping global options (``--config PATH``, ``-v``)."""
    skip = False
    for token in argv:
        if skip:
            skip = False
        elif token == "--config":
            skip = True
        elif not token.startswith("-"):
            return token
    return None


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if getattr(sys, "frozen", False) and _subcommand(argv) is None:
        argv.append("gui")  # double-clicking CivMentor.exe opens the control panel
    if _subcommand(argv) not in (
        "engine",
        "mcp",
    ):  # these keep stdout for their protocol
        _ensure_stdio()
        try:
            sys.stdout.reconfigure(errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass
    args = make_parser().parse_args(argv)
    if args.cmd not in ("engine", "mcp"):
        logging.basicConfig(
            level=logging.DEBUG if args.verbose else logging.WARNING,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
    return int(args.fn(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
