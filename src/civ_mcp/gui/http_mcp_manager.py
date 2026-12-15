"""Managed local/LAN Streamable HTTP MCP server controller for the Advisor GUI.

Runs ``python -m civ_mcp --transport streamable-http`` strictly bound to a local
IP + port (``127.0.0.1``, a detected LAN IPv4 address, or ``0.0.0.0``) with NO
public tunnel or external internet exposure.
"""

from __future__ import annotations

from collections import deque
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.request

from civ_mcp.auth import detect_local_ipv4_addresses
from civ_mcp.gui.config import GuiSettings, _win_no_window_kwargs, sanitize_local_bind_host


def get_available_bind_hosts() -> list[dict[str, str]]:
    """Return local bind IP presets (loopback, detected LAN IPs, and all local NICs)."""
    hosts: list[dict[str, str]] = [
        {
            "value": "127.0.0.1",
            "label": "127.0.0.1（仅本机回环 · 推荐）",
            "scope": "loopback",
        }
    ]
    for ip in detect_local_ipv4_addresses():
        try:
            addr = ipaddress.IPv4Address(ip)
            tag = "局域网 IP" if addr.is_private else "本机内网 IP"
        except ValueError:
            tag = "本机 IP"
        hosts.append(
            {
                "value": ip,
                "label": f"{ip}（{tag} · 同网段可连）",
                "scope": "lan",
            }
        )
    hosts.append(
        {
            "value": "0.0.0.0",
            "label": "0.0.0.0（本机全部网卡 · 本机+局域网）",
            "scope": "all_local",
        }
    )
    return hosts


def _probe_host_for(bind_host: str) -> str:
    h = sanitize_local_bind_host(bind_host)
    if h in ("0.0.0.0", "::", "localhost"):
        return "127.0.0.1"
    return h


def compute_local_mcp_urls(host: str, port: int) -> dict[str, Any]:
    """Build local/LAN reachable MCP URLs and copyable client JSON snippets."""
    clean_host = sanitize_local_bind_host(host)
    clean_port = max(1024, min(65535, int(port)))
    probe_host = _probe_host_for(clean_host)

    reachable: list[str] = []
    if clean_host in ("0.0.0.0", "::"):
        reachable.append(f"http://127.0.0.1:{clean_port}/mcp")
        for ip in detect_local_ipv4_addresses():
            url = f"http://{ip}:{clean_port}/mcp"
            if url not in reachable:
                reachable.append(url)
    elif clean_host == "::1":
        reachable.append(f"http://[::1]:{clean_port}/mcp")
    else:
        reachable.append(f"http://{clean_host}:{clean_port}/mcp")

    primary = reachable[0]
    health_host = f"[{probe_host}]" if ":" in probe_host else probe_host
    health_url = f"http://{health_host}:{clean_port}/health"

    snippet_standard = json.dumps(
        {
            "mcpServers": {
                "civ6-local": {
                    "url": primary,
                }
            }
        },
        ensure_ascii=False,
        indent=2,
    )
    snippet_gemini = json.dumps(
        {
            "mcpServers": {
                "civ6-local": {
                    "httpUrl": primary,
                    "trust": True,
                }
            }
        },
        ensure_ascii=False,
        indent=2,
    )

    return {
        "host": clean_host,
        "port": clean_port,
        "primary_mcp_url": primary,
        "probe_health_url": health_url,
        "reachable_urls": reachable,
        "is_loopback_only": clean_host in ("127.0.0.1", "localhost", "::1"),
        "client_config_json": snippet_standard,
        "gemini_config_json": snippet_gemini,
    }


def is_local_port_available(host: str, port: int) -> bool:
    """Return True if ``(host, port)`` can be bound right now."""
    bind_h = sanitize_local_bind_host(host)
    family = socket.AF_INET6 if ":" in bind_h else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as s:
        if sys.platform != "win32":
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((bind_h, int(port)))
            return True
        except OSError:
            return False


def find_free_local_port(host: str = "127.0.0.1", start_port: int = 8765) -> int:
    """Find an available local TCP port starting near ``start_port``."""
    base = max(1024, min(65000, int(start_port)))
    for candidate in range(base, min(65535, base + 100)):
        if is_local_port_available(host, candidate):
            return candidate
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_get_json(url: str, timeout: float = 1.5) -> tuple[int, dict[str, Any] | None]:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw)
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except Exception:
        return 0, None


def _http_post_mcp(
    url: str,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 4.0,
) -> tuple[int, dict[str, str], str]:
    body = json.dumps(payload).encode("utf-8")
    req_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            text = resp.read().decode("utf-8", errors="replace")
            return resp.status, resp_headers, text
    except urllib.error.HTTPError as exc:
        resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        text = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return exc.code, resp_headers, text


def _parse_mcp_http_body(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        return json.loads(text)
    for line in text.splitlines():
        if line.startswith("data:"):
            part = line[5:].strip()
            if part.startswith("{"):
                return json.loads(part)
    return {}


class LocalHttpMcpManager:
    """Lifecycle controller for the GUI-managed local Streamable HTTP MCP subprocess."""

    def __init__(self, *, python_executable: str | None = None) -> None:
        self._python = python_executable or sys.executable
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self._logs: deque[str] = deque(maxlen=120)
        self._active_cfg: dict[str, Any] | None = None
        self._effective_passcode: str = ""
        self._started_at: float | None = None
        self._last_error: str = ""
        self._last_tools: list[str] = []

    def _is_proc_alive_locked(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _active_snapshot_from(self, settings: GuiSettings) -> dict[str, Any]:
        return {
            "host": sanitize_local_bind_host(settings.http_mcp_host),
            "port": int(settings.http_mcp_port),
            "profile": settings.http_mcp_profile,
            "auth": bool(settings.http_mcp_auth),
            "passcode": settings.http_mcp_passcode.strip(),
            "stateless": bool(settings.http_mcp_stateless),
            "log_scope": settings.log_scope,
            "local_player": settings.local_player,
        }

    def _pump_logs(self, proc: subprocess.Popen[str]) -> None:
        stream = proc.stdout
        if stream is None:
            return
        try:
            for line in stream:
                cleaned = line.rstrip("\r\n")
                if cleaned:
                    with self._lock:
                        self._logs.append(cleaned)
        except Exception:
            pass

    def start(
        self,
        settings: GuiSettings,
        *,
        data_dir: Path | None = None,
        startup_timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Start (or restart if config changed) the local Streamable HTTP MCP server."""
        with self._lock:
            target = self._active_snapshot_from(settings)
            if self._is_proc_alive_locked() and self._active_cfg == target:
                st = self.status(settings)
                st["ok"] = True
                st["message"] = f"本地 HTTP MCP 服务已在运行：{st['primary_mcp_url']}"
                return st

            if self._is_proc_alive_locked():
                self._stop_locked()

            host = target["host"]
            port = target["port"]
            if not is_local_port_available(host, port):
                self._last_error = f"端口 {port} 已被占用，请更换端口或点击「找空闲端口」。"
                st = self.status(settings)
                st["ok"] = False
                st["message"] = self._last_error
                return st

            self._logs.clear()
            self._last_error = ""
            self._last_tools = []

            cmd: list[str] = [
                self._python,
                "-m",
                "civ_mcp",
                "--transport",
                "streamable-http",
                "--profile",
                target["profile"],
                "--host",
                host,
                "--port",
                str(port),
            ]
            if not target["auth"]:
                cmd.append("--no-auth")
            if target["stateless"]:
                cmd.append("--stateless-http")

            env = dict(os.environ)
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            env["CIV_MCP_LOG_SCOPE"] = target["log_scope"]
            env["CIV_MCP_PROFILE"] = target["profile"]
            env.pop("CIV_MCP_PUBLIC_URL", None)  # Strictly local IP + port only
            if target["local_player"]:
                env["CIV_MCP_LOCAL_PLAYER"] = target["local_player"]
            else:
                env.pop("CIV_MCP_LOCAL_PLAYER", None)
            if data_dir is not None:
                env["CIV_MCP_DATA_DIR"] = str(data_dir)
            elif settings.data_dir:
                env["CIV_MCP_DATA_DIR"] = settings.data_dir

            if target["auth"]:
                eff_pass = target["passcode"] or secrets.token_urlsafe(12)
                env["CIV_MCP_OAUTH_PASSCODE"] = eff_pass
                self._effective_passcode = eff_pass
            else:
                env.pop("CIV_MCP_OAUTH_PASSCODE", None)
                self._effective_passcode = ""

            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=settings.working_dir if Path(settings.working_dir).exists() else None,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    **_win_no_window_kwargs(),
                )
            except OSError as exc:
                self._last_error = f"启动本地 HTTP MCP 进程失败: {exc}"
                st = self.status(settings)
                st["ok"] = False
                st["message"] = self._last_error
                return st

            self._proc = proc
            self._active_cfg = target
            self._started_at = time.monotonic()
            self._reader_thread = threading.Thread(
                target=self._pump_logs,
                args=(proc,),
                daemon=True,
                name="civ6-http-mcp-log-reader",
            )
            self._reader_thread.start()

            urls = compute_local_mcp_urls(host, port)
            health_url = urls["probe_health_url"]

        # Poll /health outside the lock so log reader can append lines freely
        deadline = time.monotonic() + startup_timeout
        health_data: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            with self._lock:
                if self._proc is not proc:
                    break
                rc = proc.poll()
            if rc is not None:
                time.sleep(0.08)
                with self._lock:
                    tail = " | ".join(list(self._logs)[-4:])
                    self._last_error = f"服务提前退出 (code={rc})" + (f": {tail}" if tail else "")
                    self._proc = None
                    self._active_cfg = None
                    self._started_at = None
                    st = self.status(settings)
                st["ok"] = False
                st["message"] = self._last_error
                return st

            code, payload = _http_get_json(health_url, timeout=0.8)
            if code == 200 and isinstance(payload, dict) and payload.get("status") == "ok":
                health_data = payload
                break
            time.sleep(0.15)

        with self._lock:
            if health_data is None:
                self._stop_locked()
                tail = " | ".join(list(self._logs)[-3:])
                self._last_error = f"等待 {health_url} 响应超时" + (f" ({tail})" if tail else "")
                st = self.status(settings)
                st["ok"] = False
                st["message"] = self._last_error
                return st

            self._last_tools = list(health_data.get("tools") or [])
            st = self.status(settings)
            st["ok"] = True
            auth_txt = "OAuth 口令保护" if target["auth"] else "本地直连免鉴权"
            st["message"] = (
                f"已启动本地 HTTP MCP：{st['primary_mcp_url']} "
                f"（{len(self._last_tools)} 个只读工具 · {auth_txt}）"
            )
            return st

    def _stop_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._active_cfg = None
        self._started_at = None
        self._effective_passcode = ""
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
        except OSError:
            pass
        if self._reader_thread is not None:
            self._reader_thread.join(timeout=0.5)
            self._reader_thread = None

    def stop(self, settings: GuiSettings | None = None) -> dict[str, Any]:
        """Stop the local HTTP MCP server cleanly if running."""
        with self._lock:
            was_running = self._is_proc_alive_locked()
            self._stop_locked()
            self._last_error = ""
            st = self.status(settings)
            st["ok"] = True
            st["message"] = "已停止本地 HTTP MCP 服务" if was_running else "本地 HTTP MCP 服务当前未运行"
            return st

    def restart(
        self,
        settings: GuiSettings,
        *,
        data_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Force-restart the local HTTP MCP server with latest GUI settings."""
        with self._lock:
            self._stop_locked()
        return self.start(settings, data_dir=data_dir)

    def probe_connection(self, settings: GuiSettings) -> dict[str, Any]:
        """Actively test ``/health`` and real JSON-RPC ``POST /mcp`` connectivity."""
        st = self.status(settings)
        if not st["running"]:
            return {
                "ok": False,
                "message": "服务尚未启动，请先点击「▶ 启动服务」。",
                "status": st,
            }

        t0 = time.monotonic()
        health_url = st["probe_health_url"]
        code, health = _http_get_json(health_url, timeout=2.0)
        if code != 200 or not isinstance(health, dict):
            return {
                "ok": False,
                "message": f"健康检查失败 ({health_url} -> HTTP {code})",
                "status": st,
            }

        probe_host = _probe_host_for(st["host"])
        h_part = f"[{probe_host}]" if ":" in probe_host else probe_host
        mcp_url = f"http://{h_part}:{st['port']}/mcp"

        if st["auth_enabled"]:
            meta_code, meta = _http_get_json(
                f"http://{h_part}:{st['port']}/.well-known/oauth-authorization-server",
                timeout=2.0,
            )
            unauth_code, _, _ = _http_post_mcp(
                mcp_url,
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                timeout=2.0,
            )
            ms = int((time.monotonic() - t0) * 1000)
            ok = meta_code == 200 and unauth_code == 401 and isinstance(meta, dict)
            return {
                "ok": ok,
                "latency_ms": ms,
                "tools": health.get("tools", []),
                "message": (
                    f"连通正常（{ms}ms）· {len(health.get('tools', []))} 个只读工具 · "
                    f"OAuth 2.0 保护生效（未授权拦截 401）"
                    if ok
                    else f"OAuth 探测异常（metadata={meta_code}, unauth={unauth_code}）"
                ),
                "status": st,
            }

        # Direct local mode (no OAuth): run full MCP initialize + tools/list handshake!
        init_code, init_hdrs, init_raw = _http_post_mcp(
            mcp_url,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "civ6-gui-probe", "version": "1.0"},
                },
            },
            timeout=4.0,
        )
        if init_code != 200:
            return {
                "ok": False,
                "message": f"MCP initialize 失败（HTTP {init_code}）",
                "status": st,
            }
        sid = init_hdrs.get("mcp-session-id")
        extra_hdrs = {"Mcp-Session-Id": sid} if sid else {}
        if sid:
            try:
                _http_post_mcp(
                    mcp_url,
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    headers=extra_hdrs,
                    timeout=2.0,
                )
            except Exception:
                pass
        list_code, _, list_raw = _http_post_mcp(
            mcp_url,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            headers=extra_hdrs,
            timeout=4.0,
        )
        ms = int((time.monotonic() - t0) * 1000)
        if list_code != 200:
            return {
                "ok": False,
                "latency_ms": ms,
                "message": f"MCP tools/list 失败（HTTP {list_code}）",
                "status": st,
            }
        parsed = _parse_mcp_http_body(list_raw)
        tools = [t.get("name") for t in (parsed.get("result") or {}).get("tools", []) if isinstance(t, dict)]
        return {
            "ok": True,
            "latency_ms": ms,
            "tools": tools,
            "message": f"MCP 握手测试通过（{ms}ms）· 返回 {len(tools)} 个只读工具：{', '.join(tools[:4])}{'...' if len(tools) > 4 else ''}",
            "status": st,
        }

    def status(self, settings: GuiSettings | None = None) -> dict[str, Any]:
        """Return current live status, bound URLs, available local IPs, and recent logs."""
        with self._lock:
            running = self._is_proc_alive_locked()
            if not running and self._proc is not None:
                rc = self._proc.poll()
                if rc not in (None, 0) and not self._last_error:
                    self._last_error = f"服务已退出 (code={rc})"
                self._proc = None
                self._active_cfg = None
                self._started_at = None

            cfg = self._active_cfg if running and self._active_cfg else (
                self._active_snapshot_from(settings)
                if settings is not None
                else {
                    "host": "127.0.0.1",
                    "port": 8765,
                    "profile": "compact",
                    "auth": False,
                    "passcode": "",
                    "stateless": False,
                    "log_scope": "fair",
                    "local_player": "",
                }
            )
            config_dirty = bool(
                running
                and settings is not None
                and self._active_cfg is not None
                and self._active_cfg != self._active_snapshot_from(settings)
            )
            urls = compute_local_mcp_urls(cfg["host"], cfg["port"])
            uptime_s = (
                int(max(0.0, time.monotonic() - self._started_at))
                if running and self._started_at is not None
                else 0
            )
            return {
                "running": running,
                "pid": self._proc.pid if running and self._proc is not None else None,
                "host": cfg["host"],
                "port": cfg["port"],
                "profile": cfg["profile"],
                "auth_enabled": bool(cfg["auth"]),
                "passcode": self._effective_passcode if running and cfg["auth"] else "",
                "stateless": bool(cfg["stateless"]),
                "config_dirty": config_dirty,
                "uptime_s": uptime_s,
                "tools": list(self._last_tools) if running else [],
                "tool_count": len(self._last_tools) if running else 0,
                "last_error": self._last_error,
                "logs": list(self._logs)[-40:],
                "available_hosts": get_available_bind_hosts(),
                **urls,
            }
