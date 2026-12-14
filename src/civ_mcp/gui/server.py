"""Local loopback FastAPI + WebSocket backend powering the Civ 6 Advisor GUI."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from civ_mcp.gui.config import (
    GuiSettings,
    fetch_agy_account_summary,
    fetch_agy_models,
    install_observer_mod,
    load_settings,
    save_settings,
    sync_agy_mcp_config,
)
from civ_mcp.gui.pty_session import PtySession, build_agy_launch_command
from civ_mcp.sources.advisor import probe_all_sources
from civ_mcp.sources.logs import compute_turn_sync_status

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"


class WindowBridge:
    """Optional hook into the native pywebview window (always-on-top & opacity)."""

    def apply_window_prefs(self, *, always_on_top: bool, opacity: float) -> None:
        """Override in desktop host to update native window properties live."""


class SettingsUpdate(BaseModel):
    always_on_top: bool | None = None
    opacity: float | None = None
    width: int | None = None
    height: int | None = None
    sidebar_collapsed: bool | None = None
    font_size: int | None = None
    read_only: bool | None = None
    log_scope: str | None = None
    local_player: str | None = None
    mcp_server_name: str | None = None
    agy_model: str | None = None
    agy_effort: str | None = None
    auto_launch_agy: bool | None = None
    working_dir: str | None = None
    sync_mcp: bool = False


class GuiBackendState:
    """Holds live GUI settings, active PTY sessions, and auth token."""

    def __init__(
        self,
        *,
        settings_path: Path | None = None,
        window_bridge: WindowBridge | None = None,
        token: str | None = None,
        pty_factory: Callable[..., PtySession] = PtySession,
    ) -> None:
        self.settings_path = settings_path
        self.settings = load_settings(settings_path)
        self.window_bridge = window_bridge or WindowBridge()
        self.token = token or secrets.token_urlsafe(24)
        self.pty_factory = pty_factory
        self.active_sessions: set[PtySession] = set()
        self._cached_models: list[dict[str, str]] | None = None

    def close_all_sessions(self) -> None:
        for sess in list(self.active_sessions):
            sess.close()
        self.active_sessions.clear()


def create_gui_app(state: GuiBackendState | None = None) -> FastAPI:
    """Build the loopback-only FastAPI app for the Advisor Companion GUI."""
    st = state or GuiBackendState()
    app = FastAPI(title="Civ 6 MCP Advisor GUI", docs_url=None, redoc_url=None)
    app.state.gui = st

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    def _require_token(header_token: str | None) -> None:
        if not header_token or not secrets.compare_digest(header_token, st.token):
            raise HTTPException(status_code=403, detail="Invalid GUI session token")

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        html_path = STATIC_DIR / "index.html"
        html = html_path.read_text(encoding="utf-8")
        rendered = html.replace("__GUI_TOKEN__", st.token)
        return HTMLResponse(rendered)

    @app.get("/api/config")
    async def get_config(x_gui_token: str | None = Header(default=None)) -> dict[str, Any]:
        _require_token(x_gui_token)
        return {
            "settings": st.settings.to_dict(),
            "agy_command": build_agy_launch_command(st.settings),
        }

    @app.post("/api/config")
    async def update_config(
        payload: SettingsUpdate,
        x_gui_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_token(x_gui_token)
        merged = st.settings.to_dict()
        updates = payload.model_dump(exclude_none=True, exclude={"sync_mcp"})
        merged.update(updates)
        st.settings = GuiSettings.from_dict(merged)
        save_settings(st.settings, st.settings_path)

        st.window_bridge.apply_window_prefs(
            always_on_top=st.settings.always_on_top,
            opacity=st.settings.opacity,
        )

        sync_ok: bool | None = None
        sync_msg: str | None = None
        if payload.sync_mcp:
            sync_ok, sync_msg = await asyncio.to_thread(sync_agy_mcp_config, st.settings)

        return {
            "settings": st.settings.to_dict(),
            "agy_command": build_agy_launch_command(st.settings),
            "sync_ok": sync_ok,
            "sync_message": sync_msg,
        }

    @app.post("/api/sync-mcp")
    async def api_sync_mcp(x_gui_token: str | None = Header(default=None)) -> dict[str, Any]:
        _require_token(x_gui_token)
        ok, msg = await asyncio.to_thread(sync_agy_mcp_config, st.settings)
        return {"ok": ok, "message": msg}

    @app.post("/api/install-mod")
    async def api_install_mod(x_gui_token: str | None = Header(default=None)) -> dict[str, Any]:
        _require_token(x_gui_token)
        ok, msg = await asyncio.to_thread(
            install_observer_mod, Path(st.settings.working_dir)
        )
        return {"ok": ok, "message": msg}

    @app.get("/api/models")
    async def api_models(
        refresh: bool = False,
        x_gui_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_token(x_gui_token)
        if refresh or st._cached_models is None:
            st._cached_models = await asyncio.to_thread(fetch_agy_models)
        return {"models": st._cached_models}

    @app.get("/api/status")
    async def api_status(x_gui_token: str | None = Header(default=None)) -> dict[str, Any]:
        _require_token(x_gui_token)
        bundle, agy_info = await asyncio.gather(
            probe_all_sources(player_hint=st.settings.local_player or None),
            asyncio.to_thread(fetch_agy_account_summary),
        )
        humans = [
            {
                "player_id": p.player_id,
                "civ": p.display_civ,
                "nickname": p.nickname or "",
                "label": p.label,
                "hint": p.nickname or p.display_civ,
            }
            for p in bundle.logs.human_players
        ]
        sv = bundle.latest_save
        sync = compute_turn_sync_status(bundle.logs)
        return {
            "sources": {
                "tuner": {
                    "online": bool(bundle.tuner.reachable and bundle.tuner.in_game),
                    "partial": bool(bundle.tuner.reachable and not bundle.tuner.in_game),
                    "detail": (
                        f"T{bundle.tuner.turn} ({bundle.tuner.civ_type})"
                        + (" · 你的回合" if bundle.tuner.is_turn_active else " · 等待其他玩家")
                        if bundle.tuner.reachable and bundle.tuner.in_game
                        else (bundle.tuner.reason or "Offline")
                    ),
                },
                "observer": {
                    "online": bundle.observer.latest_snapshot is not None,
                    "installed": bundle.observer.mod_installed,
                    "detail": (
                        f"T{bundle.observer.latest_snapshot.get('turn', '?')} ({bundle.observer.snapshot_count} 条快照)"
                        if bundle.observer.latest_snapshot is not None
                        else ("已安装，等待游戏写入" if bundle.observer.mod_installed else "未安装（可选）")
                    ),
                },
                "logs": {
                    "online": bundle.logs.available,
                    "turn": bundle.logs.latest_turn,
                    "role": bundle.logs.lobby.role,
                    "lobby_mode": bundle.logs.lobby.lobby_mode,
                    "turn_sync": sync.summary,
                    "updated": (
                        f"{bundle.logs.last_updated:%m-%d %H:%M:%S}"
                        if bundle.logs.last_updated
                        else None
                    ),
                    "detail": (
                        f"T{bundle.logs.latest_turn} · {bundle.logs.lobby.role}"
                        + (f" ({sync.summary})" if sync.is_half_flushed else "")
                        if bundle.logs.available
                        else "未检测到日志"
                    ),
                },
                "saves": {
                    "online": sv is not None,
                    "detail": (
                        f"{sv.name} ({sv.era or '?'} · {sv.difficulty or '?'} · {sv.game_speed or '?'})"
                        if sv is not None
                        else "未检测到存档"
                    ),
                },
                "screen": {
                    "online": bool(bundle.window.get("window_found")),
                    "detail": (
                        f"已检测到游戏窗口 ({bundle.window['window_size'][0]}x{bundle.window['window_size'][1]})"
                        if bundle.window.get("window_found")
                        else ("游戏进程运行中，窗口不可见" if bundle.window.get("process_running") else "《文明 6》未运行")
                    ),
                },
            },
            "humans": humans,
            "local_player": bundle.logs.local_player.label if bundle.logs.local_player else None,
            "agy": agy_info,
        }

    @app.websocket("/ws/terminal")
    async def terminal_ws(
        ws: WebSocket,
        token: str = Query(default=""),
        cols: int = Query(default=100),
        rows: int = Query(default=30),
        launch_agy: bool = Query(default=False),
    ) -> None:
        if not token or not secrets.compare_digest(token, st.token):
            await ws.close(code=1008)
            return
        await ws.accept()

        session: PtySession | None = None
        reader_task: asyncio.Task[None] | None = None

        async def _spawn_session(r_cols: int, r_rows: int, auto_agy: bool) -> None:
            nonlocal session, reader_task
            if reader_task is not None:
                reader_task.cancel()
                try:
                    await reader_task
                except asyncio.CancelledError:
                    pass
                reader_task = None
            if session is not None:
                st.active_sessions.discard(session)
                session.close()
                session = None

            sess = st.pty_factory(
                st.settings, rows=r_rows, cols=r_cols, launch_agy=auto_agy
            )
            try:
                await asyncio.to_thread(sess.start)
            except Exception as exc:
                await ws.send_json({"type": "output", "data": f"\r\n[终端启动失败] {exc}\r\n"})
                return

            session = sess
            st.active_sessions.add(sess)

            async def _pump() -> None:
                while sess.is_alive():
                    chunk = await asyncio.to_thread(sess.read_chunk, 4096)
                    if not chunk:
                        await asyncio.sleep(0.02)
                        continue
                    try:
                        await ws.send_json({"type": "output", "data": chunk})
                    except Exception:
                        break
                try:
                    await ws.send_json(
                        {"type": "exit", "message": "\r\n[终端会话已退出，可点击上方“重启终端”或“启动 agy”重新开始]\r\n"}
                    )
                except Exception:
                    pass

            reader_task = asyncio.create_task(_pump())

        await _spawn_session(cols, rows, launch_agy)

        try:
            while True:
                raw = await ws.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                mtype = msg.get("type")
                if mtype == "input" and session is not None:
                    data = str(msg.get("data", ""))
                    if data:
                        await asyncio.to_thread(session.write, data)
                elif mtype == "resize" and session is not None:
                    c = int(msg.get("cols", cols))
                    r = int(msg.get("rows", rows))
                    await asyncio.to_thread(session.resize, c, r)
                elif mtype == "restart":
                    c = int(msg.get("cols", cols))
                    r = int(msg.get("rows", rows))
                    auto = bool(msg.get("launch_agy", False))
                    await _spawn_session(c, r, auto)
        except WebSocketDisconnect:
            pass
        finally:
            if reader_task is not None:
                reader_task.cancel()
            if session is not None:
                st.active_sessions.discard(session)
                session.close()

    return app
