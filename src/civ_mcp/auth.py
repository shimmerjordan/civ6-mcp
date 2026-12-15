"""Minimal, hardened OAuth 2.0 Authorization Server Provider for Streamable HTTP MCP.

Designed for connecting official Gemini App ("Connected Apps -> Custom apps")
or remote MCP clients over an on-demand HTTPS tunnel (Tailscale Funnel or
Cloudflare Tunnel) with:

1. **Dynamic Client Registration (RFC 7591)** with a strict ``redirect_uri``
   hostname whitelist (default: ``oauth-redirect.googleusercontent.com``,
   optionally ``localhost`` / ``127.0.0.1`` for local testing).
2. **Interactive Passcode Consent Page** (``/oauth/login``) validated with
   ``secrets.compare_digest`` against a local one-time or user-configured strong
   passcode (``CIV_MCP_OAUTH_PASSCODE``).
3. **Brute-Force Rate Limiting**: 5 consecutive failed attempts lock out login
   for 15 minutes (``900s``), returning HTTP ``429 Too Many Requests``.
4. **PKCE + Ephemeral Session Tokens**: Tokens live strictly in memory for the
   duration of the gaming session; stopping the server immediately revokes access.
"""

from __future__ import annotations

from dataclasses import dataclass
import html
import ipaddress
import os
import secrets
import socket
import time
from typing import Any
from urllib.parse import urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

OAUTH_PASSCODE_ENV = "CIV_MCP_OAUTH_PASSCODE"
OAUTH_ALLOWED_HOSTS_ENV = "CIV_MCP_OAUTH_ALLOWED_REDIRECT_HOSTS"
OAUTH_ALLOW_LOCALHOST_ENV = "CIV_MCP_OAUTH_ALLOW_LOCALHOST"

DEFAULT_GOOGLE_REDIRECT_HOSTS: frozenset[str] = frozenset(
    {
        "oauth-redirect.googleusercontent.com",
    }
)
LOCALHOST_REDIRECT_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1"})


@dataclass
class _PendingAuthTxn:
    txn_id: str
    client_id: str
    client_name: str
    params: AuthorizationParams
    expires_at: float


class PasscodeRateLimiter:
    """Locks out interactive login after ``max_failures`` consecutive wrong passcodes."""

    def __init__(self, *, max_failures: int = 5, lockout_seconds: int = 900) -> None:
        self.max_failures = max(1, int(max_failures))
        self.lockout_seconds = max(1, int(lockout_seconds))
        self._failures: dict[str, int] = {}
        self._locked_until: dict[str, float] = {}

    def remaining_lockout(self, key: str, now: float | None = None) -> int:
        ts = time.monotonic() if now is None else now
        until = self._locked_until.get(key, 0.0)
        if until <= ts:
            if key in self._locked_until:
                self._locked_until.pop(key, None)
                self._failures.pop(key, None)
            return 0
        return int(until - ts) + 1

    def record_failure(self, key: str, now: float | None = None) -> tuple[int, int]:
        """Record a failed attempt. Returns ``(failure_count, lockout_seconds_remaining)``."""
        ts = time.monotonic() if now is None else now
        rem = self.remaining_lockout(key, ts)
        if rem > 0:
            return self.max_failures, rem
        cnt = self._failures.get(key, 0) + 1
        self._failures[key] = cnt
        if cnt >= self.max_failures:
            self._locked_until[key] = ts + self.lockout_seconds
            return cnt, self.lockout_seconds
        return cnt, 0

    def record_success(self, key: str) -> None:
        self._failures.pop(key, None)
        self._locked_until.pop(key, None)


def parse_allowed_redirect_hosts(
    *,
    allow_localhost: bool = True,
    extra_hosts: str | None = None,
) -> set[str]:
    """Build the set of permitted OAuth ``redirect_uri`` hostnames."""
    hosts = set(DEFAULT_GOOGLE_REDIRECT_HOSTS)
    if allow_localhost:
        hosts.update(LOCALHOST_REDIRECT_HOSTS)
    raw_extra = (
        extra_hosts
        if extra_hosts is not None
        else os.environ.get(OAUTH_ALLOWED_HOSTS_ENV, "")
    )
    for part in raw_extra.split(","):
        cleaned = part.strip().lower()
        if cleaned:
            hosts.add(cleaned)
    return hosts


def validate_redirect_uri(uri: str, allowed_hosts: set[str]) -> tuple[bool, str]:
    """Ensure ``uri`` uses HTTPS (or HTTP only on loopback) and targets a whitelisted host."""
    try:
        parsed = urlparse(uri)
    except ValueError:
        return False, "Malformed redirect_uri"
    host = (parsed.hostname or "").lower()
    scheme = (parsed.scheme or "").lower()
    if not host or host not in allowed_hosts:
        return (
            False,
            f"redirect_uri host '{host or '?'}' is not in whitelist ({', '.join(sorted(allowed_hosts))})",
        )
    if host in LOCALHOST_REDIRECT_HOSTS:
        if scheme not in ("http", "https"):
            return False, "Loopback redirect_uri must use http or https"
    else:
        if scheme != "https":
            return False, "Remote redirect_uri must use https"
    return True, ""


def generate_strong_passcode() -> str:
    """Generate a readable, high-entropy one-time session passcode (~128 bits)."""
    raw = secrets.token_urlsafe(18)
    return raw


class Civ6OAuthProvider(
    OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]
):
    """Self-contained OAuth 2.0 provider for personal Gemini App Custom Apps integration."""

    def __init__(
        self,
        *,
        issuer_url: str,
        passcode: str | None = None,
        allowed_redirect_hosts: set[str] | None = None,
        allow_localhost_redirects: bool = True,
        max_failures: int = 5,
        lockout_seconds: int = 900,
        access_token_ttl: int = 86400,
        refresh_token_ttl: int = 86400 * 30,
        auth_code_ttl: int = 300,
    ) -> None:
        self.issuer_url = issuer_url.rstrip("/")
        self.passcode = (passcode or os.environ.get(OAUTH_PASSCODE_ENV, "")).strip() or generate_strong_passcode()
        self.allowed_redirect_hosts = (
            set(allowed_redirect_hosts)
            if allowed_redirect_hosts is not None
            else parse_allowed_redirect_hosts(allow_localhost=allow_localhost_redirects)
        )
        self.rate_limiter = PasscodeRateLimiter(
            max_failures=max_failures, lockout_seconds=lockout_seconds
        )
        self.access_token_ttl = access_token_ttl
        self.refresh_token_ttl = refresh_token_ttl
        self.auth_code_ttl = auth_code_ttl

        self._clients: dict[str, OAuthClientInformationFull] = {}
        self._pending_txns: dict[str, _PendingAuthTxn] = {}
        self._auth_codes: dict[str, AuthorizationCode] = {}
        self._access_tokens: dict[str, AccessToken] = {}
        self._refresh_tokens: dict[str, RefreshToken] = {}

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self._clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not client_info.redirect_uris:
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description="At least one redirect_uri is required.",
            )
        for ruri in client_info.redirect_uris:
            ok, reason = validate_redirect_uri(str(ruri), self.allowed_redirect_hosts)
            if not ok:
                raise RegistrationError(
                    error="invalid_redirect_uri",
                    error_description=reason,
                )
        if not client_info.client_id:
            raise RegistrationError(
                error="invalid_client_metadata",
                error_description="Missing client_id.",
            )
        self._clients[client_info.client_id] = client_info

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        ok, reason = validate_redirect_uri(
            str(params.redirect_uri), self.allowed_redirect_hosts
        )
        if not ok:
            raise AuthorizeError(error="access_denied", error_description=reason)

        self._prune_expired_txns()
        txn_id = secrets.token_urlsafe(24)
        self._pending_txns[txn_id] = _PendingAuthTxn(
            txn_id=txn_id,
            client_id=client.client_id or "",
            client_name=client.client_name or client.client_id or "MCP Client",
            params=params,
            expires_at=time.time() + self.auth_code_ttl,
        )
        return f"{self.issuer_url}/oauth/login?txn={txn_id}"

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        code = self._auth_codes.get(authorization_code)
        if code is None:
            return None
        if code.client_id != client.client_id or code.expires_at < time.time():
            self._auth_codes.pop(authorization_code, None)
            return None
        return code

    async def exchange_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: AuthorizationCode,
    ) -> OAuthToken:
        # Single-use authorization code
        self._auth_codes.pop(authorization_code.code, None)
        return self._issue_token_pair(
            client_id=client.client_id or authorization_code.client_id,
            scopes=authorization_code.scopes,
            resource=authorization_code.resource,
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        rt = self._refresh_tokens.get(refresh_token)
        if rt is None:
            return None
        if rt.client_id != client.client_id:
            return None
        if rt.expires_at is not None and rt.expires_at < time.time():
            self._refresh_tokens.pop(refresh_token, None)
            return None
        return rt

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        self._refresh_tokens.pop(refresh_token.token, None)
        granted = scopes or refresh_token.scopes
        return self._issue_token_pair(
            client_id=client.client_id or refresh_token.client_id,
            scopes=granted,
            resource=refresh_token.resource,
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        at = self._access_tokens.get(token)
        if at is None:
            return None
        if at.expires_at is not None and at.expires_at < time.time():
            self._access_tokens.pop(token, None)
            return None
        return at

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self._access_tokens.pop(token.token, None)
        self._refresh_tokens.pop(token.token, None)

    def _issue_token_pair(
        self,
        *,
        client_id: str,
        scopes: list[str],
        resource: str | None = None,
    ) -> OAuthToken:
        now = int(time.time())
        access_str = secrets.token_urlsafe(32)
        refresh_str = secrets.token_urlsafe(32)
        self._access_tokens[access_str] = AccessToken(
            token=access_str,
            client_id=client_id,
            scopes=list(scopes),
            expires_at=now + self.access_token_ttl,
            resource=resource,
        )
        self._refresh_tokens[refresh_str] = RefreshToken(
            token=refresh_str,
            client_id=client_id,
            scopes=list(scopes),
            expires_at=now + self.refresh_token_ttl,
            resource=resource,
        )
        return OAuthToken(
            access_token=access_str,
            token_type="Bearer",
            expires_in=self.access_token_ttl,
            scope=" ".join(scopes) if scopes else None,
            refresh_token=refresh_str,
        )

    def _prune_expired_txns(self) -> None:
        now = time.time()
        expired = [k for k, v in self._pending_txns.items() if v.expires_at < now]
        for k in expired:
            self._pending_txns.pop(k, None)

    def _client_key(self, request: Request) -> str:
        fwd = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        if fwd:
            return fwd
        return request.client.host if request.client else "unknown"

    def _render_login_html(
        self,
        txn: _PendingAuthTxn,
        *,
        error_msg: str = "",
        locked_seconds: int = 0,
    ) -> str:
        c_name = html.escape(txn.client_name)
        r_host = html.escape(urlparse(str(txn.params.redirect_uri)).hostname or "")
        err_html = (
            f'<div class="err">{html.escape(error_msg)}</div>' if error_msg else ""
        )
        disabled = "disabled" if locked_seconds > 0 else ""
        return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Civ 6 MCP Advisor · OAuth 授权</title>
<style>
  body {{ margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
    background:#0d121a; color:#e6edf5; font-family:"Segoe UI","Microsoft YaHei UI",sans-serif; padding:16px; }}
  .card {{ width:100%; max-width:390px; background:#182231; border:1px solid #d8b262;
    border-radius:10px; padding:22px; box-shadow:0 12px 32px rgba(0,0,0,0.55); }}
  h1 {{ margin:0 0 8px; font-size:18px; color:#d8b262; }}
  .meta {{ font-size:12px; color:#8b9bb0; line-height:1.5; margin-bottom:14px; }}
  .meta strong {{ color:#e6edf5; }}
  label {{ display:block; font-size:12px; color:#b8c7da; margin-bottom:6px; }}
  input[type=password] {{ width:100%; box-sizing:border-box; padding:9px 10px; border-radius:6px;
    border:1px solid #2e405b; background:#0c1118; color:#e6edf5; font-size:14px; margin-bottom:14px; }}
  button {{ width:100%; padding:10px; border-radius:6px; border:1px solid #d8b262;
    background:rgba(216,178,98,0.2); color:#f3d284; font-weight:700; font-size:14px; cursor:pointer; }}
  button:hover:not(:disabled) {{ background:rgba(216,178,98,0.34); }}
  button:disabled {{ opacity:0.45; cursor:not-allowed; }}
  .err {{ background:rgba(224,108,117,0.16); border:1px solid #e06c75; color:#f4a4aa;
    padding:8px 10px; border-radius:6px; font-size:12px; margin-bottom:12px; }}
</style>
</head>
<body>
  <div class="card">
    <h1>🏛️ Civ 6 MCP Advisor 授权</h1>
    <div class="meta">
      请求客户端：<strong>{c_name}</strong><br />
      回调域名：<strong>{r_host}</strong>（已通过白名单校验）<br />
      权限范围：<strong>仅只读战略军师查询（零游戏修改权限）</strong>
    </div>
    {err_html}
    <form method="post" action="/oauth/login">
      <input type="hidden" name="txn" value="{html.escape(txn.txn_id)}" />
      <label for="passcode">请输入本机终端显示的一次性授权口令：</label>
      <input id="passcode" name="passcode" type="password" autocomplete="one-time-code" required autofocus {disabled} />
      <button type="submit" {disabled}>批准只读接入</button>
    </form>
  </div>
</body>
</html>"""

    async def handle_login_get(self, request: Request) -> Response:
        self._prune_expired_txns()
        txn_id = request.query_params.get("txn", "").strip()
        txn = self._pending_txns.get(txn_id)
        if txn is None:
            return HTMLResponse(
                "<h3>授权会话已过期或无效，请回到 Gemini 客户端重新发起连接。</h3>",
                status_code=400,
            )
        rem = self.rate_limiter.remaining_lockout(self._client_key(request))
        err = f"连续输错次数过多，已锁定，请 {rem} 秒后重试。" if rem > 0 else ""
        return HTMLResponse(
            self._render_login_html(txn, error_msg=err, locked_seconds=rem),
            status_code=429 if rem > 0 else 200,
        )

    async def handle_login_post(self, request: Request) -> Response:
        self._prune_expired_txns()
        form = await request.form()
        txn_id = str(form.get("txn", "")).strip()
        supplied = str(form.get("passcode", "")).strip()

        txn = self._pending_txns.get(txn_id)
        if txn is None:
            return HTMLResponse(
                "<h3>授权会话已过期或无效，请回到 Gemini 客户端重新发起连接。</h3>",
                status_code=400,
            )

        ckey = self._client_key(request)
        rem = self.rate_limiter.remaining_lockout(ckey)
        if rem > 0:
            return HTMLResponse(
                self._render_login_html(
                    txn,
                    error_msg=f"连续失败已触发保护锁定，请 {rem} 秒后重试。",
                    locked_seconds=rem,
                ),
                status_code=429,
            )

        if not supplied or not secrets.compare_digest(supplied, self.passcode):
            cnt, lock_s = self.rate_limiter.record_failure(ckey)
            if lock_s > 0:
                msg = f"口令错误已达 {cnt} 次，已锁定 15 分钟（{lock_s} 秒）。"
                return HTMLResponse(
                    self._render_login_html(txn, error_msg=msg, locked_seconds=lock_s),
                    status_code=429,
                )
            left = self.rate_limiter.max_failures - cnt
            return HTMLResponse(
                self._render_login_html(
                    txn, error_msg=f"授权口令不正确（剩余 {left} 次尝试机会）。"
                ),
                status_code=401,
            )

        self.rate_limiter.record_success(ckey)
        self._pending_txns.pop(txn_id, None)

        code_str = secrets.token_urlsafe(32)
        scopes = list(txn.params.scopes or ["civ6:read"])
        self._auth_codes[code_str] = AuthorizationCode(
            code=code_str,
            scopes=scopes,
            expires_at=time.time() + self.auth_code_ttl,
            client_id=txn.client_id,
            code_challenge=txn.params.code_challenge,
            redirect_uri=txn.params.redirect_uri,
            redirect_uri_provided_explicitly=txn.params.redirect_uri_provided_explicitly,
            resource=txn.params.resource,
        )
        redirect_to = construct_redirect_uri(
            str(txn.params.redirect_uri),
            code=code_str,
            state=txn.params.state,
        )
        return RedirectResponse(url=redirect_to, status_code=302)

    def create_login_routes(self) -> list[Route]:
        return [
            Route("/oauth/login", endpoint=self.handle_login_get, methods=["GET"]),
            Route("/oauth/login", endpoint=self.handle_login_post, methods=["POST"]),
        ]

    def build_auth_settings(self, *, resource_path: str = "/mcp") -> AuthSettings:
        resource_url = f"{self.issuer_url}{resource_path}"
        return AuthSettings(
            issuer_url=AnyHttpUrl(self.issuer_url),
            resource_server_url=AnyHttpUrl(resource_url),
            client_registration_options=ClientRegistrationOptions(
                enabled=True,
                valid_scopes=["civ6:read"],
                default_scopes=["civ6:read"],
            ),
            revocation_options=RevocationOptions(enabled=True),
            required_scopes=[],
            # Tokens are ephemeral random secrets issued exclusively by this
            # single-purpose local server; disabling strict RFC 8707 resource
            # matching avoids rejecting OAuth clients that omit `resource`.
            validate_token_resource=False,
        )


def detect_local_ipv4_addresses() -> list[str]:
    """Return local non-loopback IPv4 addresses (primary LAN IP first, zero external traffic)."""
    seen: list[str] = []

    def _add(ip: str) -> None:
        s = (ip or "").strip()
        if not s or s in seen:
            return
        try:
            addr = ipaddress.IPv4Address(s)
        except ValueError:
            return
        if addr.is_loopback or addr.is_link_local or addr.is_unspecified:
            return
        seen.append(s)

    # Primary outbound interface lookup via UDP connect (OS route table only, sends 0 packets)
    for probe in ("10.255.255.255", "192.0.2.1"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect((probe, 1))
                _add(sock.getsockname()[0])
        except OSError:
            pass

    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            _add(str(info[4][0]))
    except OSError:
        pass

    return seen


def build_transport_security(
    *,
    public_url: str | None = None,
    host: str = "127.0.0.1",
    extra_hosts: list[str] | None = None,
) -> TransportSecuritySettings:
    """Allow loopback + bound LAN/local IPs + optional HTTPS tunnel host."""
    allowed_hosts: list[str] = [
        "127.0.0.1",
        "127.0.0.1:*",
        "localhost",
        "localhost:*",
        "[::1]",
        "[::1]:*",
    ]
    allowed_origins: list[str] = [
        "http://127.0.0.1",
        "http://127.0.0.1:*",
        "http://localhost",
        "http://localhost:*",
        "https://127.0.0.1",
        "https://127.0.0.1:*",
        "https://localhost",
        "https://localhost:*",
    ]

    def _allow_host(h: str) -> None:
        clean = (h or "").strip().lower()
        if not clean or clean in ("0.0.0.0", "::", "*"):
            return
        for entry in (clean, f"{clean}:*"):
            if entry not in allowed_hosts:
                allowed_hosts.append(entry)
        for origin in (
            f"http://{clean}",
            f"http://{clean}:*",
            f"https://{clean}",
            f"https://{clean}:*",
        ):
            if origin not in allowed_origins:
                allowed_origins.append(origin)

    if host in ("0.0.0.0", "::", ""):
        for local_ip in detect_local_ipv4_addresses():
            _allow_host(local_ip)
        try:
            _allow_host(socket.gethostname())
        except OSError:
            pass
    elif host not in ("127.0.0.1", "localhost", "::1"):
        _allow_host(host)

    for h in extra_hosts or []:
        _allow_host(h)

    if public_url:
        parsed = urlparse(public_url)
        pub_host = (parsed.hostname or "").lower()
        if pub_host:
            _allow_host(pub_host)
            scheme = parsed.scheme or "https"
            if parsed.port:
                origin = f"{scheme}://{pub_host}:{parsed.port}"
                if origin not in allowed_origins:
                    allowed_origins.append(origin)

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )
