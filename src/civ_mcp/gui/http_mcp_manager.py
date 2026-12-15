"""Managed Streamable HTTP/HTTPS MCP server controller for the Advisor GUI.

Supports:
- Native local/LAN **HTTPS** (auto-generated persisted self-signed TLS cert with SANs
  for ``localhost``, ``127.0.0.1``, and detected LAN IPs — zero public exposure).
- Plain local/LAN **HTTP** (for local test tools that don't require HTTPS).
- Optional **Public HTTPS Domain** mode (e.g. Tailscale Funnel / reverse proxy for
  Google's cloud Gemini Custom Apps, which cannot reach private LAN/loopback IPs).
- Full **OAuth 2.0** with pre-registered **Client ID + Client Secret** (supports both
  ``client_secret_post`` and ``client_secret_basic``) + PKCE + interactive passcode
  consent + RFC 7591 Dynamic Client Registration.
"""

from __future__ import annotations

from collections import deque
import ipaddress
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from civ_mcp.auth import (
    OAUTH_ALLOWED_HOSTS_ENV,
    OAUTH_CLIENT_ID_ENV,
    OAUTH_CLIENT_SECRET_ENV,
    OAUTH_PASSCODE_ENV,
    detect_local_ipv4_addresses,
    ensure_local_tls_cert,
)
from civ_mcp.gui.config import GuiSettings, _win_no_window_kwargs, sanitize_local_bind_host
from civ_mcp.sources.paths import get_data_dir


def detect_tailscale_magic_dns_url() -> str | None:
    """Read-only probe for local Tailscale MagicDNS hostname (never starts Funnel)."""
    ts_exe = shutil.which("tailscale")
    if not ts_exe and sys.platform == "win32":
        cand = Path(r"C:\Program Files\Tailscale\tailscale.exe")
        if cand.exists():
            ts_exe = str(cand)
    if not ts_exe:
        return None
    try:
        proc = subprocess.run(
            [ts_exe, "status", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.5,
            **_win_no_window_kwargs(),
        )
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout or "{}")
        if data.get("BackendState") == "Running":
            dns = str((data.get("Self") or {}).get("DNSName") or "").strip().rstrip(".")
            if dns:
                return f"https://{dns}"
    except Exception:
        pass
    return None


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


def compute_local_mcp_urls(
    host: str,
    port: int,
    *,
    tls_mode: str = "self_signed",
    public_url: str = "",
) -> dict[str, Any]:
    """Build reachable MCP URLs, OAuth endpoints, and copyable client JSON snippet."""
    clean_host = sanitize_local_bind_host(host)
    clean_port = max(1024, min(65535, int(port)))
    eff_mode = tls_mode if tls_mode in ("self_signed", "http", "public_https") else "self_signed"
    local_scheme = "https" if eff_mode == "self_signed" else "http"
    probe_host = _probe_host_for(clean_host)

    reachable: list[str] = []
    if eff_mode == "public_https" and public_url.strip():
        pub_base = public_url.strip().rstrip("/")
        if not pub_base.startswith("https://"):
            pub_base = f"https://{pub_base.lstrip('/')}"
        reachable.append(f"{pub_base}/mcp")
        issuer_base = pub_base
    else:
        if clean_host in ("0.0.0.0", "::"):
            reachable.append(f"{local_scheme}://127.0.0.1:{clean_port}/mcp")
            for ip in detect_local_ipv4_addresses():
                url = f"{local_scheme}://{ip}:{clean_port}/mcp"
                if url not in reachable:
                    reachable.append(url)
        elif clean_host == "::1":
            reachable.append(f"{local_scheme}://[::1]:{clean_port}/mcp")
        else:
            reachable.append(f"{local_scheme}://{clean_host}:{clean_port}/mcp")
        issuer_base = reachable[0].removesuffix("/mcp")

    primary = reachable[0]
    health_host = f"[{probe_host}]" if ":" in probe_host else probe_host
    health_url = f"{local_scheme}://{health_host}:{clean_port}/health"

    snippet_standard = json.dumps(
        {
            "mcpServers": {
                "civ6-advisor": {
                    "url": primary,
                }
            }
        },
        ensure_ascii=False,
        indent=2,
    )

    return {
        "host": clean_host,
        "port": clean_port,
        "tls_mode": eff_mode,
        "local_scheme": local_scheme,
        "public_url": public_url.strip().rstrip("/") if eff_mode == "public_https" else "",
        "issuer_url": issuer_base,
        "primary_mcp_url": primary,
        "authorize_url": f"{issuer_base}/authorize",
        "token_url": f"{issuer_base}/token",
        "oauth_metadata_url": f"{issuer_base}/.well-known/oauth-authorization-server",
        "probe_health_url": health_url,
        "reachable_urls": reachable,
        "is_loopback_only": clean_host in ("127.0.0.1", "localhost", "::1"),
        "client_config_json": snippet_standard,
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


def _local_ssl_context(url: str) -> ssl.SSLContext | None:
    if not url.startswith("https://"):
        return None
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_get_raw(
    url: str, *, timeout: float = 1.8, follow_redirects: bool = True
) -> tuple[int, dict[str, str], str]:
    req = urllib.request.Request(url, method="GET")
    ssl_ctx = _local_ssl_context(url)
    handlers: list[Any] = []
    if ssl_ctx is not None:
        handlers.append(urllib.request.HTTPSHandler(context=ssl_ctx))
    if not follow_redirects:
        handlers.append(_NoRedirectHandler())
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            body = resp.read().decode("utf-8", errors="replace")
            return resp.status, hdrs, body
    except urllib.error.HTTPError as exc:
        hdrs = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return exc.code, hdrs, body
    except Exception:
        return 0, {}, ""


def _http_get_json(url: str, timeout: float = 1.8) -> tuple[int, dict[str, Any] | None]:
    code, _, raw = _http_get_raw(url, timeout=timeout, follow_redirects=True)
    if code == 0 or not raw:
        return code, None
    try:
        return code, json.loads(raw)
    except ValueError:
        return code, None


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
    ssl_ctx = _local_ssl_context(url)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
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
    """Lifecycle controller for the GUI-managed Streamable HTTP/HTTPS MCP subprocess."""

    def __init__(self, *, python_executable: str | None = None) -> None:
        self._python = python_executable or sys.executable
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self._logs: deque[str] = deque(maxlen=120)
        self._active_cfg: dict[str, Any] | None = None
        self._started_at: float | None = None
        self._last_error: str = ""
        self._last_tools: list[str] = []
        self._cert_path: str = ""
        self._cached_tailscale_url: str | None = None
        self._tailscale_probed: bool = False

    def _is_proc_alive_locked(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _active_snapshot_from(self, settings: GuiSettings) -> dict[str, Any]:
        return {
            "tls_mode": settings.http_mcp_tls_mode,
            "host": sanitize_local_bind_host(settings.http_mcp_host),
            "port": int(settings.http_mcp_port),
            "public_url": settings.http_mcp_public_url.strip().rstrip("/"),
            "profile": settings.http_mcp_profile,
            "auth": bool(settings.http_mcp_auth),
            "client_id": settings.http_mcp_client_id.strip(),
            "client_secret": settings.http_mcp_client_secret.strip(),
            "passcode": settings.http_mcp_passcode.strip(),
            "redirect_hosts": settings.http_mcp_redirect_hosts.strip(),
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
        """Start (or restart if config changed) the Streamable HTTP/HTTPS MCP server."""
        with self._lock:
            target = self._active_snapshot_from(settings)
            if self._is_proc_alive_locked() and self._active_cfg == target:
                st = self.status(settings)
                st["ok"] = True
                st["message"] = f"MCP 服务已在运行：{st['primary_mcp_url']}"
                return st

            if self._is_proc_alive_locked():
                self._stop_locked()

            tls_mode = target["tls_mode"]
            host = target["host"]
            port = target["port"]
            public_url = target["public_url"]

            if tls_mode == "public_https":
                if not public_url or not public_url.startswith("https://"):
                    self._last_error = "公网 HTTPS 模式必须填写有效的 https:// 域名（例如 Tailscale Funnel 域名）。"
                    st = self.status(settings)
                    st["ok"] = False
                    st["message"] = self._last_error
                    return st
                if not target["auth"]:
                    self._last_error = "公网 HTTPS 模式强制要求开启 OAuth 2.0 认证以保障安全。"
                    st = self.status(settings)
                    st["ok"] = False
                    st["message"] = self._last_error
                    return st

            if tls_mode == "http" and target["auth"] and host not in ("127.0.0.1", "localhost", "::1", "0.0.0.0"):
                self._last_error = "非回环局域网 IP 开启 OAuth 2.0 时必须使用「本地 HTTPS」模式（RFC 8414 要求）。"
                st = self.status(settings)
                st["ok"] = False
                st["message"] = self._last_error
                return st

            if not is_local_port_available(host, port):
                self._last_error = f"端口 {port} 已被占用，请更换端口或点击「查空闲」。"
                st = self.status(settings)
                st["ok"] = False
                st["message"] = self._last_error
                return st

            self._logs.clear()
            self._last_error = ""
            self._last_tools = []
            self._cert_path = ""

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

            eff_data_dir = data_dir or (
                Path(settings.data_dir).expanduser() if settings.data_dir else get_data_dir()
            )
            if tls_mode == "self_signed":
                try:
                    cert_p, key_p = ensure_local_tls_cert(
                        eff_data_dir / "certs", extra_ips=[host]
                    )
                    self._cert_path = str(cert_p)
                    cmd.extend(["--ssl-certfile", str(cert_p), "--ssl-keyfile", str(key_p)])
                except Exception as exc:
                    self._last_error = f"生成本地 HTTPS 证书失败: {exc}"
                    st = self.status(settings)
                    st["ok"] = False
                    st["message"] = self._last_error
                    return st
            elif tls_mode == "public_https":
                cmd.extend(["--public-url", public_url])

            if not target["auth"]:
                cmd.append("--no-auth")
            if target["stateless"]:
                cmd.append("--stateless-http")

            env = dict(os.environ)
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            env["CIV_MCP_LOG_SCOPE"] = target["log_scope"]
            env["CIV_MCP_PROFILE"] = target["profile"]
            env.pop("CIV_MCP_PUBLIC_URL", None)
            if target["local_player"]:
                env["CIV_MCP_LOCAL_PLAYER"] = target["local_player"]
            else:
                env.pop("CIV_MCP_LOCAL_PLAYER", None)
            env["CIV_MCP_DATA_DIR"] = str(eff_data_dir)

            if target["auth"]:
                env[OAUTH_CLIENT_ID_ENV] = target["client_id"]
                env[OAUTH_CLIENT_SECRET_ENV] = target["client_secret"]
                env[OAUTH_PASSCODE_ENV] = target["passcode"]
                if target["redirect_hosts"]:
                    env[OAUTH_ALLOWED_HOSTS_ENV] = target["redirect_hosts"]
                else:
                    env.pop(OAUTH_ALLOWED_HOSTS_ENV, None)
            else:
                for k in (
                    OAUTH_CLIENT_ID_ENV,
                    OAUTH_CLIENT_SECRET_ENV,
                    OAUTH_PASSCODE_ENV,
                    OAUTH_ALLOWED_HOSTS_ENV,
                ):
                    env.pop(k, None)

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
                self._last_error = f"启动 MCP HTTP/HTTPS 进程失败: {exc}"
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

            urls = compute_local_mcp_urls(
                host, port, tls_mode=tls_mode, public_url=public_url
            )
            health_url = urls["probe_health_url"]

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

            code, payload = _http_get_json(health_url, timeout=0.9)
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
            auth_txt = "OAuth 2.0 (ID+秘钥)" if target["auth"] else "免鉴权直连"
            st["message"] = (
                f"已启动 MCP 服务：{st['primary_mcp_url']} "
                f"（{len(self._last_tools)} 个只读工具 · {auth_txt}）"
            )
            return st

    def _stop_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._active_cfg = None
        self._started_at = None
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
        """Stop the MCP server cleanly if running."""
        with self._lock:
            was_running = self._is_proc_alive_locked()
            self._stop_locked()
            self._last_error = ""
            st = self.status(settings)
            st["ok"] = True
            st["message"] = "已停止外部 MCP 服务" if was_running else "外部 MCP 服务当前未运行"
            return st

    def restart(
        self,
        settings: GuiSettings,
        *,
        data_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Force-restart the MCP server with latest GUI settings."""
        with self._lock:
            self._stop_locked()
        return self.start(settings, data_dir=data_dir)

    def probe_connection(self, settings: GuiSettings) -> dict[str, Any]:
        """Actively test ``/health`` and OAuth/JSON-RPC handshake over local HTTP/HTTPS."""
        st = self.status(settings)
        if not st["running"]:
            return {
                "ok": False,
                "message": "服务尚未启动，请先点击「▶ 保存并启动」。",
                "status": st,
            }

        t0 = time.monotonic()
        health_url = st["probe_health_url"]
        code, health = _http_get_json(health_url, timeout=2.5)
        if code != 200 or not isinstance(health, dict):
            return {
                "ok": False,
                "message": f"健康检查失败 ({health_url} -> HTTP {code})",
                "status": st,
            }

        probe_host = _probe_host_for(st["host"])
        h_part = f"[{probe_host}]" if ":" in probe_host else probe_host
        local_base = f"{st['local_scheme']}://{h_part}:{st['port']}"
        mcp_url = f"{local_base}/mcp"

        if st["auth_enabled"]:
            meta_code, meta = _http_get_json(
                f"{local_base}/.well-known/oauth-authorization-server",
                timeout=2.5,
            )
            unauth_code, _, _ = _http_post_mcp(
                mcp_url,
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                timeout=2.5,
            )
            # Also verify static OAuth Client ID + Google redirect URI reaches /oauth/login
            auth_qs = urllib.parse.urlencode(
                {
                    "response_type": "code",
                    "client_id": st["client_id"],
                    "redirect_uri": "https://oauth-redirect.googleusercontent.com/r/civ6-probe",
                    "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
                    "code_challenge_method": "S256",
                    "state": "probe",
                }
            )
            auth_code, auth_hdrs, _ = _http_get_raw(
                f"{local_base}/authorize?{auth_qs}",
                timeout=2.5,
                follow_redirects=False,
            )
            ms = int((time.monotonic() - t0) * 1000)
            login_ok = auth_code == 302 and "/oauth/login?txn=" in auth_hdrs.get("location", "")
            ok = meta_code == 200 and unauth_code == 401 and isinstance(meta, dict) and login_ok
            return {
                "ok": ok,
                "latency_ms": ms,
                "tools": health.get("tools", []),
                "message": (
                    f"连通正常（{ms}ms · {st['local_scheme'].upper()}）· "
                    f"{len(health.get('tools', []))} 个只读工具 · "
                    f"OAuth ID/秘钥与授权页就绪（未授权已拦截 401）"
                    if ok
                    else f"OAuth 探测异常（metadata={meta_code}, unauth={unauth_code}, authorize={auth_code}）"
                ),
                "status": st,
            }

        init_code, init_hdrs, _ = _http_post_mcp(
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
            "message": f"MCP 握手通过（{ms}ms · {st['local_scheme'].upper()}）· 返回 {len(tools)} 个只读工具",
            "status": st,
        }

    def status(self, settings: GuiSettings | None = None) -> dict[str, Any]:
        """Return current live status, HTTPS/OAuth credentials, URLs, and logs."""
        with self._lock:
            if not self._tailscale_probed:
                self._cached_tailscale_url = detect_tailscale_magic_dns_url()
                self._tailscale_probed = True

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
                    "tls_mode": "self_signed",
                    "host": "127.0.0.1",
                    "port": 8765,
                    "public_url": "",
                    "profile": "compact",
                    "auth": True,
                    "client_id": "",
                    "client_secret": "",
                    "passcode": "",
                    "redirect_hosts": "",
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
            urls = compute_local_mcp_urls(
                cfg["host"],
                cfg["port"],
                tls_mode=cfg["tls_mode"],
                public_url=cfg["public_url"],
            )
            uptime_s = (
                int(max(0.0, time.monotonic() - self._started_at))
                if running and self._started_at is not None
                else 0
            )
            return {
                "running": running,
                "pid": self._proc.pid if running and self._proc is not None else None,
                "profile": cfg["profile"],
                "auth_enabled": bool(cfg["auth"]),
                "client_id": cfg["client_id"] if cfg["auth"] else "",
                "client_secret": cfg["client_secret"] if cfg["auth"] else "",
                "passcode": cfg["passcode"] if cfg["auth"] else "",
                "redirect_hosts": cfg["redirect_hosts"],
                "stateless": bool(cfg["stateless"]),
                "config_dirty": config_dirty,
                "uptime_s": uptime_s,
                "tools": list(self._last_tools) if running else [],
                "tool_count": len(self._last_tools) if running else 0,
                "cert_path": self._cert_path,
                "detected_tailscale_url": self._cached_tailscale_url,
                "last_error": self._last_error,
                "logs": list(self._logs)[-40:],
                "available_hosts": get_available_bind_hosts(),
                **urls,
            }
