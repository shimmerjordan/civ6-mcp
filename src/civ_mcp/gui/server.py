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
    fetch_gemini_account_summary,
    fetch_gemini_models,
    install_observer_mod,
    load_settings,
    save_settings,
    sync_all_mcp_configs,
)
from civ_mcp.gui.http_mcp_manager import LocalHttpMcpManager, find_free_local_port
from civ_mcp.gui.pty_session import PtySession, build_cli_launch_command
from civ_mcp.gui.storage import (
    clean_agy_conversations,
    clear_storage_bucket,
    compact_agy_conversations,
    delete_gemini_session,
    export_data_backup,
    get_storage_overview,
    list_agy_conversations,
    list_gemini_sessions,
    migrate_data_dir,
    open_folder_in_os,
    save_session_meta,
)
from civ_mcp.sources.advisor import probe_all_sources
from civ_mcp.sources.logs import compute_turn_sync_status, read_log_telemetry
from civ_mcp.sources.matches import (
    archive_current_match,
    delete_archived_match,
    get_available_turns,
    group_saves_by_campaign,
    list_archived_matches,
    load_active_context,
    rename_archived_match,
    save_active_context,
)
from civ_mcp.sources.paths import get_data_dir, get_exports_dir, get_logs_dir, get_matches_dir, get_saves_root_dir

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
    mcp_profile: str | None = None
    log_scope: str | None = None
    local_player: str | None = None
    mcp_server_name: str | None = None
    http_mcp_host: str | None = None
    http_mcp_port: int | None = None
    http_mcp_profile: str | None = None
    http_mcp_auth: bool | None = None
    http_mcp_passcode: str | None = None
    http_mcp_auto_start: bool | None = None
    http_mcp_stateless: bool | None = None
    cli_provider: str | None = None
    agy_model: str | None = None
    agy_effort: str | None = None
    agy_mode: str | None = None
    gemini_model: str | None = None
    auto_launch_agy: bool | None = None
    working_dir: str | None = None
    data_dir: str | None = None
    sync_mcp: bool = False


class ContextUpdate(BaseModel):
    match_id: str | None = None
    target_turn: int | None = None  # 0 or None -> latest turn
    reset_turn: bool = False
    selected_save: str | None = None


class ArchiveMatchRequest(BaseModel):
    name: str | None = None
    notes: str = ""


class RenameMatchRequest(BaseModel):
    name: str
    notes: str | None = None


class SessionMetaRequest(BaseModel):
    alias: str | None = None
    note: str | None = None
    match_id: str | None = None
    pinned: bool | None = None


class ConversationCompactRequest(BaseModel):
    ids: list[str] = []
    delete_backups: bool = False


class ConversationCleanRequest(BaseModel):
    ids: list[str] = []
    older_than: str | None = None
    keep_recent: int | None = None


class ClearBucketRequest(BaseModel):
    bucket: str


class MigrateDataDirRequest(BaseModel):
    data_dir: str
    copy_existing: bool = True
    sync_mcp: bool = True


class OpenFolderRequest(BaseModel):
    target: str = "data_dir"  # "data_dir" | "matches" | "exports" | "saves" | custom path under known roots
    path: str | None = None


class HttpMcpActionRequest(BaseModel):
    http_mcp_host: str | None = None
    http_mcp_port: int | None = None
    http_mcp_profile: str | None = None
    http_mcp_auth: bool | None = None
    http_mcp_passcode: str | None = None
    http_mcp_auto_start: bool | None = None
    http_mcp_stateless: bool | None = None


class GuiBackendState:
    """Holds live GUI settings, active PTY sessions, and auth token."""

    def __init__(
        self,
        *,
        settings_path: Path | None = None,
        data_dir: Path | None = None,
        logs_dir: Path | None = None,
        saves_dir: Path | None = None,
        window_bridge: WindowBridge | None = None,
        token: str | None = None,
        pty_factory: Callable[..., PtySession] = PtySession,
        http_mcp_manager: LocalHttpMcpManager | None = None,
    ) -> None:
        self.settings_path = settings_path
        self._explicit_data_dir = data_dir
        self._explicit_logs_dir = logs_dir
        self._explicit_saves_dir = saves_dir
        self.settings = load_settings(settings_path)
        self.window_bridge = window_bridge or WindowBridge()
        self.token = token or secrets.token_urlsafe(24)
        self.pty_factory = pty_factory
        self.http_mcp = http_mcp_manager or LocalHttpMcpManager()
        self.active_sessions: set[PtySession] = set()
        self._cached_models: dict[str, list[dict[str, str]]] = {}

    @property
    def data_dir(self) -> Path:
        if self._explicit_data_dir is not None:
            return self._explicit_data_dir
        if self.settings.data_dir:
            return Path(self.settings.data_dir).expanduser()
        return get_data_dir()

    def close_all_sessions(self) -> None:
        for sess in list(self.active_sessions):
            sess.close()
        self.active_sessions.clear()
        self.http_mcp.stop()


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
            "agy_command": build_cli_launch_command(st.settings),
            "active_context": load_active_context(data_dir=st.data_dir).to_dict(),
            "http_mcp": st.http_mcp.status(st.settings),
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
            sync_ok, sync_msg = await asyncio.to_thread(sync_all_mcp_configs, st.settings)

        return {
            "settings": st.settings.to_dict(),
            "agy_command": build_cli_launch_command(st.settings),
            "http_mcp": st.http_mcp.status(st.settings),
            "sync_ok": sync_ok,
            "sync_message": sync_msg,
        }

    # ------------------------------------------------------------------
    # Local / LAN Streamable HTTP MCP Server Controller (No Public Exposure)
    # ------------------------------------------------------------------

    def _apply_http_mcp_overrides(payload: HttpMcpActionRequest | None) -> None:
        if payload is None:
            return
        updates = payload.model_dump(exclude_none=True)
        if not updates:
            return
        merged = st.settings.to_dict()
        merged.update(updates)
        st.settings = GuiSettings.from_dict(merged)
        save_settings(st.settings, st.settings_path)

    @app.get("/api/http-mcp/status")
    async def api_http_mcp_status(x_gui_token: str | None = Header(default=None)) -> dict[str, Any]:
        _require_token(x_gui_token)
        return st.http_mcp.status(st.settings)

    @app.post("/api/http-mcp/start")
    async def api_http_mcp_start(
        payload: HttpMcpActionRequest | None = None,
        x_gui_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_token(x_gui_token)
        _apply_http_mcp_overrides(payload)
        res = await asyncio.to_thread(st.http_mcp.start, st.settings, data_dir=st.data_dir)
        res["settings"] = st.settings.to_dict()
        return res

    @app.post("/api/http-mcp/restart")
    async def api_http_mcp_restart(
        payload: HttpMcpActionRequest | None = None,
        x_gui_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_token(x_gui_token)
        _apply_http_mcp_overrides(payload)
        res = await asyncio.to_thread(st.http_mcp.restart, st.settings, data_dir=st.data_dir)
        res["settings"] = st.settings.to_dict()
        return res

    @app.post("/api/http-mcp/stop")
    async def api_http_mcp_stop(x_gui_token: str | None = Header(default=None)) -> dict[str, Any]:
        _require_token(x_gui_token)
        return await asyncio.to_thread(st.http_mcp.stop, st.settings)

    @app.post("/api/http-mcp/test")
    async def api_http_mcp_test(x_gui_token: str | None = Header(default=None)) -> dict[str, Any]:
        _require_token(x_gui_token)
        return await asyncio.to_thread(st.http_mcp.probe_connection, st.settings)

    @app.get("/api/http-mcp/free-port")
    async def api_http_mcp_free_port(
        host: str = "127.0.0.1",
        start_port: int = 8765,
        x_gui_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_token(x_gui_token)
        port = await asyncio.to_thread(find_free_local_port, host, start_port)
        return {"host": host, "port": port}

    @app.post("/api/sync-mcp")
    async def api_sync_mcp(x_gui_token: str | None = Header(default=None)) -> dict[str, Any]:
        _require_token(x_gui_token)
        ok, msg = await asyncio.to_thread(sync_all_mcp_configs, st.settings)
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
        provider: str | None = None,
        refresh: bool = False,
        x_gui_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_token(x_gui_token)
        prov = (provider or st.settings.cli_provider or "agy").strip().lower()
        if prov not in ("agy", "gemini"):
            prov = "agy"
        if refresh or prov not in st._cached_models:
            fetcher = fetch_gemini_models if prov == "gemini" else fetch_agy_models
            st._cached_models[prov] = await asyncio.to_thread(fetcher)
        return {"provider": prov, "models": st._cached_models[prov]}

    # ------------------------------------------------------------------
    # Match Archives, Save Campaigns, & Turn Time-Travel Context
    # ------------------------------------------------------------------

    @app.get("/api/matches")
    async def api_matches(x_gui_token: str | None = Header(default=None)) -> dict[str, Any]:
        _require_token(x_gui_token)
        ctx = load_active_context(data_dir=st.data_dir)
        live_logs_dir = st._explicit_logs_dir or get_logs_dir()
        live_snap = await asyncio.to_thread(
            read_log_telemetry,
            logs_dir=live_logs_dir,
            player_hint=st.settings.local_player or None,
        )
        live_turns = list(live_snap.available_turns)
        archived = await asyncio.to_thread(list_archived_matches, st.data_dir)
        save_groups = await asyncio.to_thread(
            group_saves_by_campaign, st._explicit_saves_dir
        )

        # Available turns for whichever match is currently active
        if ctx.match_id == "live":
            active_turns = live_turns
        else:
            active_turns = await asyncio.to_thread(
                get_available_turns,
                match_id=ctx.match_id,
                data_dir=st.data_dir,
            )

        return {
            "active_context": ctx.to_dict(),
            "active_turns": active_turns,
            "live": {
                "available": live_snap.available,
                "latest_turn": live_snap.latest_turn,
                "turns": live_turns,
                "role": live_snap.lobby.role,
                "lobby_mode": live_snap.lobby.lobby_mode,
                "humans": [p.label for p in live_snap.human_players],
                "updated": (
                    f"{live_snap.last_updated:%Y-%m-%d %H:%M:%S}"
                    if live_snap.last_updated
                    else None
                ),
            },
            "archived": [m.to_dict() for m in archived],
            "save_groups": save_groups,
        }

    @app.post("/api/context")
    async def api_update_context(
        payload: ContextUpdate,
        x_gui_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_token(x_gui_token)
        ctx = load_active_context(data_dir=st.data_dir)
        if payload.match_id is not None:
            mid = payload.match_id.strip() or "live"
            if mid != "live":
                archived_ids = {m.match_id for m in list_archived_matches(st.data_dir)}
                if mid not in archived_ids:
                    raise HTTPException(status_code=404, detail=f"Match '{mid}' not found")
            if mid != ctx.match_id:
                ctx.match_id = mid
                # Reset turn filter when switching matches unless explicitly supplied
                if payload.target_turn is None:
                    ctx.target_turn = None
        if payload.reset_turn:
            ctx.target_turn = None
        elif payload.target_turn is not None:
            ctx.target_turn = payload.target_turn if payload.target_turn >= 1 else None
        if payload.selected_save is not None:
            ctx.selected_save = payload.selected_save.strip() or None

        save_active_context(ctx, data_dir=st.data_dir)
        turns = (
            list(
                read_log_telemetry(
                    logs_dir=st._explicit_logs_dir or get_logs_dir()
                ).available_turns
            )
            if ctx.match_id == "live"
            else get_available_turns(match_id=ctx.match_id, data_dir=st.data_dir)
        )
        return {"active_context": ctx.to_dict(), "active_turns": turns}

    @app.post("/api/matches/archive")
    async def api_archive_match(
        payload: ArchiveMatchRequest,
        x_gui_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_token(x_gui_token)
        ok, msg, meta = await asyncio.to_thread(
            archive_current_match,
            payload.name,
            notes=payload.notes,
            logs_dir=st._explicit_logs_dir,
            saves_dir=st._explicit_saves_dir,
            data_dir=st.data_dir,
        )
        return {"ok": ok, "message": msg, "match": meta.to_dict() if meta else None}

    @app.post("/api/matches/{match_id}/rename")
    async def api_rename_match(
        match_id: str,
        payload: RenameMatchRequest,
        x_gui_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_token(x_gui_token)
        ok, msg = await asyncio.to_thread(
            rename_archived_match,
            match_id,
            payload.name,
            notes=payload.notes,
            data_dir=st.data_dir,
        )
        return {"ok": ok, "message": msg}

    @app.delete("/api/matches/{match_id}")
    async def api_delete_match(
        match_id: str,
        x_gui_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_token(x_gui_token)
        ok, msg = await asyncio.to_thread(delete_archived_match, match_id, st.data_dir)
        return {"ok": ok, "message": msg}

    # ------------------------------------------------------------------
    # Historical agy Conversations Management
    # ------------------------------------------------------------------

    @app.get("/api/conversations")
    async def api_conversations(
        sort: str = "age",
        provider: str | None = None,
        x_gui_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_token(x_gui_token)
        prov = (provider or st.settings.cli_provider or "agy").strip().lower()
        if prov == "gemini":
            return await asyncio.to_thread(
                list_gemini_sessions,
                working_dir=st.settings.working_dir,
                data_dir=st.data_dir,
            )
        res = await asyncio.to_thread(
            list_agy_conversations, sort=sort, limit=0, data_dir=st.data_dir
        )
        res["provider"] = "agy"
        return res

    @app.post("/api/conversations/{conv_id}/meta")
    async def api_conversation_meta(
        conv_id: str,
        payload: SessionMetaRequest,
        x_gui_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_token(x_gui_token)
        ok, msg, entry = await asyncio.to_thread(
            save_session_meta,
            conv_id,
            alias=payload.alias,
            note=payload.note,
            match_id=payload.match_id,
            pinned=payload.pinned,
            data_dir=st.data_dir,
        )
        return {"ok": ok, "message": msg, "meta": entry}

    @app.post("/api/conversations/compact")
    async def api_conversations_compact(
        payload: ConversationCompactRequest,
        x_gui_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_token(x_gui_token)
        ok, msg = await asyncio.to_thread(
            compact_agy_conversations,
            payload.ids,
            delete_backups=payload.delete_backups,
        )
        return {"ok": ok, "message": msg}

    @app.post("/api/conversations/clean")
    async def api_conversations_clean(
        payload: ConversationCleanRequest,
        provider: str = "agy",
        x_gui_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_token(x_gui_token)
        if provider == "gemini" and payload.ids:
            ok, msg = await asyncio.to_thread(
                delete_gemini_session,
                payload.ids[0],
                working_dir=st.settings.working_dir,
            )
            return {"ok": ok, "message": msg}
        ok, msg = await asyncio.to_thread(
            clean_agy_conversations,
            payload.ids,
            older_than=payload.older_than,
            keep_recent=payload.keep_recent,
            data_dir=st.data_dir,
        )
        return {"ok": ok, "message": msg}

    # ------------------------------------------------------------------
    # Self-Managed Local Storage Dashboard & Controls
    # ------------------------------------------------------------------

    @app.get("/api/storage")
    async def api_storage(x_gui_token: str | None = Header(default=None)) -> dict[str, Any]:
        _require_token(x_gui_token)
        return await asyncio.to_thread(
            get_storage_overview,
            data_dir=st.data_dir,
            saves_dir=st._explicit_saves_dir,
            include_agy=True,
        )

    @app.post("/api/storage/clear")
    async def api_storage_clear(
        payload: ClearBucketRequest,
        x_gui_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_token(x_gui_token)
        ok, msg = await asyncio.to_thread(
            clear_storage_bucket,
            payload.bucket,
            data_dir=st.data_dir,
            saves_dir=st._explicit_saves_dir,
        )
        return {"ok": ok, "message": msg}

    @app.post("/api/storage/export")
    async def api_storage_export(
        x_gui_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_token(x_gui_token)
        ok, msg, zpath = await asyncio.to_thread(export_data_backup, st.data_dir)
        return {"ok": ok, "message": msg, "path": str(zpath) if zpath else None}

    @app.post("/api/storage/data-dir")
    async def api_storage_data_dir(
        payload: MigrateDataDirRequest,
        x_gui_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_token(x_gui_token)
        ok, msg, new_path = await asyncio.to_thread(
            migrate_data_dir,
            payload.data_dir,
            copy_existing=payload.copy_existing,
            old_dir=st.data_dir,
        )
        if not ok or new_path is None:
            return {"ok": False, "message": msg}

        st.settings.data_dir = str(new_path)
        st._explicit_data_dir = new_path
        save_settings(st.settings, st.settings_path)
        sync_msg = None
        if payload.sync_mcp:
            _, sync_msg = await asyncio.to_thread(sync_all_mcp_configs, st.settings)
        return {
            "ok": True,
            "message": msg + (f"；{sync_msg}" if sync_msg else ""),
            "data_dir": str(new_path),
            "settings": st.settings.to_dict(),
        }

    @app.post("/api/storage/open")
    async def api_storage_open(
        payload: OpenFolderRequest,
        x_gui_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_token(x_gui_token)
        if payload.target == "matches":
            target = st.data_dir / "matches"
        elif payload.target == "exports":
            target = st.data_dir / "exports"
        elif payload.target == "captures":
            target = st.data_dir / "captures"
        elif payload.target == "saves":
            target = st._explicit_saves_dir or get_saves_root_dir()
        elif payload.target == "custom_save" and payload.path:
            saves_root = (st._explicit_saves_dir or get_saves_root_dir()).resolve()
            cand = Path(payload.path).resolve()
            if saves_root not in cand.parents and cand != saves_root:
                return {"ok": False, "message": "拒绝打开非 Civ 6 存档目录之外的路径"}
            target = cand
        else:
            target = st.data_dir
        ok, msg = await asyncio.to_thread(open_folder_in_os, target)
        return {"ok": ok, "message": msg}

    # ------------------------------------------------------------------
    # Live 5-Channel Data Sources & Account Status
    # ------------------------------------------------------------------

    @app.get("/api/status")
    async def api_status(x_gui_token: str | None = Header(default=None)) -> dict[str, Any]:
        _require_token(x_gui_token)
        ctx = load_active_context(data_dir=st.data_dir)
        bundle, agy_info, gemini_info = await asyncio.gather(
            probe_all_sources(
                player_hint=st.settings.local_player or None,
                logs_dir=st._explicit_logs_dir if ctx.match_id == "live" else None,
                saves_dir=st._explicit_saves_dir,
                data_dir=st.data_dir,
                match_id=ctx.match_id,
                turn=ctx.target_turn,
            ),
            asyncio.to_thread(fetch_agy_account_summary),
            asyncio.to_thread(fetch_gemini_account_summary),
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
            "active_context": ctx.to_dict(),
            "available_turns": list(bundle.logs.available_turns),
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
                    "online": bool(
                        bundle.observer.latest_snapshot is not None
                        or bundle.observer.native_lua.has_activity
                    ),
                    "installed": bundle.observer.mod_installed,
                    "detail": (
                        f"Mod T{bundle.observer.latest_snapshot.get('turn', '?')} ({bundle.observer.snapshot_count} 条快照)"
                        if bundle.observer.latest_snapshot is not None
                        else (
                            f"零 Mod 原生实况 ({len(bundle.observer.native_lua.active_trade_routes)} 条商路 · "
                            f"{len(bundle.observer.native_lua.selected_city_coords)} 城坐标)"
                            if bundle.observer.native_lua.has_activity
                            else ("Mod 已安装，等待写入" if bundle.observer.mod_installed else "未安装可选 Mod")
                        )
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
                        f"T{sv.turn if sv.turn is not None else '?'} · {sv.name} ({sv.era or '?'} · {sv.difficulty or '?'})"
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
            "gemini": gemini_info,
            "http_mcp": st.http_mcp.status(st.settings),
        }

    # ------------------------------------------------------------------
    # Interactive ConPTY Terminal WebSocket (agy / gemini + --resume)
    # ------------------------------------------------------------------

    @app.websocket("/ws/terminal")
    async def terminal_ws(
        ws: WebSocket,
        token: str = Query(default=""),
        cols: int = Query(default=100),
        rows: int = Query(default=30),
        launch_agy: bool = Query(default=False),
        provider: str | None = Query(default=None),
        resume_id: str | None = Query(default=None),
    ) -> None:
        if not token or not secrets.compare_digest(token, st.token):
            await ws.close(code=1008)
            return
        await ws.accept()

        session: PtySession | None = None
        reader_task: asyncio.Task[None] | None = None

        async def _spawn_session(
            r_cols: int,
            r_rows: int,
            auto_cli: bool,
            cli_prov: str | None = None,
            res_id: str | None = None,
        ) -> None:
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
                st.settings,
                rows=r_rows,
                cols=r_cols,
                launch_agy=auto_cli,
                cli_provider=cli_prov or st.settings.cli_provider,
                resume_id=res_id,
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
                        {"type": "exit", "message": "\r\n[终端会话已退出，可点击上方“启动”或“纯终端”重新开始]\r\n"}
                    )
                except Exception:
                    pass

            reader_task = asyncio.create_task(_pump())

        await _spawn_session(cols, rows, launch_agy, provider, resume_id)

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
                    prov_msg = msg.get("provider")
                    prov_clean = str(prov_msg).strip().lower() if prov_msg else None
                    rid = msg.get("resume_id")
                    rid_clean = str(rid).strip() if rid else None
                    await _spawn_session(c, r, auto, prov_clean, rid_clean)
        except WebSocketDisconnect:
            pass
        finally:
            if reader_task is not None:
                reader_task.cancel()
            if session is not None:
                st.active_sessions.discard(session)
                session.close()

    return app
