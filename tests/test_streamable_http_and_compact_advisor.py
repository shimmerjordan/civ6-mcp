"""Tests for Milestones 1-4: Southbound lock serialization, 6 compact read-only advisor tools,
turn-level caching, civ6_novice_advisor prompt, OAuth 2.0 DCR/PKCE/lockout, and Streamable HTTP /mcp.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from mcp.server.mcpserver.exceptions import ToolError
import pytest
from starlette.testclient import TestClient

from civ_mcp.advisor_tools import (
    COMPACT_ADVISOR_TOOL_NAMES,
    TurnAdvisorCache,
    _query_cities_detail,
    _query_diplomacy_and_city_states,
    _query_tech_civic_status,
    _query_turn_briefing,
    _query_units_and_threats,
)
from civ_mcp.auth import (
    PasscodeRateLimiter,
    parse_allowed_redirect_hosts,
    validate_redirect_uri,
)
from civ_mcp.connection import GameConnection
from civ_mcp.game_state import GameState
from civ_mcp.prompts import build_novice_advisor_prompt
from civ_mcp.server import build_streamable_http_app
from test_zero_mod_deep_sources import _build_framed_civ6save, _build_rich_mp_logs


class TestSouthboundLockAndTimeout:
    def test_concurrent_execute_read_serializes_connect_and_commands(self):
        conn = GameConnection(host="127.0.0.1", port=4318)
        connect_calls = 0
        active_execs = 0
        max_concurrent_execs = 0

        async def fake_connect():
            nonlocal connect_calls
            connect_calls += 1
            await asyncio.sleep(0.02)
            conn.gamecore_index = 1
            conn.ingame_index = 2
            conn._writer = object()  # type: ignore[assignment]
            conn._reader = object()  # type: ignore[assignment]

        async def fake_locked_execute(state_idx, lua_code, timeout):
            nonlocal active_execs, max_concurrent_execs
            active_execs += 1
            max_concurrent_execs = max(max_concurrent_execs, active_execs)
            await asyncio.sleep(0.01)
            active_execs -= 1
            return [f"OK|{state_idx}|{lua_code}"]

        # Patch is_connected cleanly via dummy writer with is_closing()
        class _DummyWriter:
            def is_closing(self):
                return False

            def close(self):
                pass

            async def wait_closed(self):
                pass

        async def fake_connect_clean():
            nonlocal connect_calls
            connect_calls += 1
            await asyncio.sleep(0.015)
            conn.gamecore_index = 1
            conn.ingame_index = 2
            conn._writer = _DummyWriter()  # type: ignore[assignment]
            conn._reader = object()  # type: ignore[assignment]

        conn.connect = fake_connect_clean  # type: ignore[method-assign]
        conn._locked_execute = fake_locked_execute  # type: ignore[method-assign]

        async def run_10():
            return await asyncio.gather(*(conn.execute_read(f"q{i}") for i in range(10)))

        results = asyncio.run(run_10())
        assert len(results) == 10
        assert connect_calls == 1  # Strictly connected once inside global lock!
        assert max_concurrent_execs == 1  # Zero overlapping FireTuner commands!


class TestCompactAdvisorToolsAndCache:
    def test_cold_start_raises_explicit_tool_error(self, tmp_path):
        conn = GameConnection(host="127.0.0.1", port=1, connect_timeout=0.2)
        gs = GameState(conn)
        cache = TurnAdvisorCache()
        with pytest.raises(ToolError) as exc_info:
            asyncio.run(
                _query_turn_briefing(
                    gs,
                    cache,
                    logs_dir=tmp_path / "NoLogs",
                    saves_dir=tmp_path / "NoSaves",
                    data_dir=tmp_path / "NoData",
                )
            )
        assert "当前无法读取" in str(exc_info.value)

    def test_compact_tools_fallback_to_zero_mod_and_hit_turn_cache(self, tmp_path):
        ldir = _build_rich_mp_logs(tmp_path / "Logs")
        sroot = tmp_path / "Saves"
        ddir = tmp_path / "Data"
        _build_framed_civ6save(
            sroot / "Multi" / "auto" / "AutoSave_0086.Civ6Save",
            turn=86,
            clusters=[
                [
                    ("LOC_CITY_NAME_POKROVKA", False),
                    ("LOC_CITY_NAME_GELONUS", False),
                    ("LOC_CITY_NAME_ISTANBUL", True),
                ],
                [("LOC_CITY_NAME_RIO_DE_JANEIRO", False)],
                [("LOC_CITY_NAME_RA_KEDET", False)],
                [("LOC_CITY_NAME_VALLETTA", False)],
            ],
            coords=[("LOC_CITY_NAME_POKROVKA", 20, 28, 0)],
        )

        # Unreachable FireTuner -> seamless Zero-Mod fallback + turn caching!
        conn = GameConnection(host="127.0.0.1", port=1, connect_timeout=0.1)
        gs = GameState(conn)
        cache = TurnAdvisorCache()

        b1 = asyncio.run(
            _query_turn_briefing(gs, cache, logs_dir=ldir, saves_dir=sroot, data_dir=ddir)
        )
        assert len(b1) <= 3800
        assert "Gelonus" in b1
        assert cache.misses == 1 and cache.hits == 0

        # Second call on same turn hits memory cache!
        b2 = asyncio.run(
            _query_turn_briefing(gs, cache, logs_dir=ldir, saves_dir=sroot, data_dir=ddir)
        )
        assert b2 == b1
        assert cache.hits == 1

        # force_refresh bypasses cache
        b3 = asyncio.run(
            _query_turn_briefing(
                gs, cache, force_refresh=True, logs_dir=ldir, saves_dir=sroot, data_dir=ddir
            )
        )
        assert b3 == b1
        assert cache.hits == 1  # did not increment hit counter

        # Verify all other compact advisor tools return structured Zero-Mod data
        cities_txt = asyncio.run(
            _query_cities_detail(gs, cache, logs_dir=ldir, saves_dir=sroot, data_dir=ddir)
        )
        assert "Pokrovka" in cities_txt and "Gelonus" in cities_txt

        tech_txt = asyncio.run(
            _query_tech_civic_status(gs, cache, logs_dir=ldir, saves_dir=sroot, data_dir=ddir)
        )
        assert "Metal Casting" in tech_txt and "Naval Tradition" in tech_txt

        diplo_txt = asyncio.run(
            _query_diplomacy_and_city_states(gs, cache, logs_dir=ldir, saves_dir=sroot, data_dir=ddir)
        )
        assert "Valletta" in diplo_txt

        units_txt = asyncio.run(
            _query_units_and_threats(gs, cache, logs_dir=ldir, saves_dir=sroot, data_dir=ddir)
        )
        assert "Courser" in units_txt

    def test_novice_advisor_prompt_contains_3_part_structure(self):
        prompt = build_novice_advisor_prompt("第 1 回合怎么坐城？")
        assert "本回合 Top 3 具体行动指令" in prompt
        assert "背后的《文明 6》机制解释" in prompt
        assert "未来 5～10 回合的短期目标" in prompt
        assert "第 1 回合怎么坐城？" in prompt


class TestOAuthAndStreamableHttp:
    def test_redirect_whitelist_and_rate_limiter(self):
        hosts = parse_allowed_redirect_hosts(allow_localhost=False)
        assert validate_redirect_uri("https://oauth-redirect.googleusercontent.com/r/abc", hosts)[0] is True
        assert validate_redirect_uri("http://oauth-redirect.googleusercontent.com/r/abc", hosts)[0] is False
        assert validate_redirect_uri("https://evil.example.com/cb", hosts)[0] is False
        assert validate_redirect_uri("http://127.0.0.1:9999/cb", hosts)[0] is False

        hosts_local = parse_allowed_redirect_hosts(allow_localhost=True)
        assert validate_redirect_uri("http://127.0.0.1:9999/cb", hosts_local)[0] is True

        rl = PasscodeRateLimiter(max_failures=5, lockout_seconds=900)
        for i in range(4):
            cnt, lock = rl.record_failure("1.2.3.4", now=100.0)
            assert cnt == i + 1 and lock == 0
        cnt5, lock5 = rl.record_failure("1.2.3.4", now=100.0)
        assert cnt5 == 5 and lock5 == 900
        assert rl.remaining_lockout("1.2.3.4", now=200.0) > 700
        assert rl.remaining_lockout("1.2.3.4", now=1001.0) == 0

    def test_full_oauth_pkce_dcr_lockout_and_streamable_http_mcp(self):
        app, provider, _ = build_streamable_http_app(
            profile="compact",
            host="127.0.0.1",
            port=8765,
            public_url="https://civ6-demo.tail1234.ts.net",
            passcode="Civ6Secret!2026",
            enable_auth=True,
            allow_localhost_redirects=False,
            stateless_http=True,
        )
        assert provider is not None
        headers_host = {"Host": "civ6-demo.tail1234.ts.net"}

        with TestClient(app, base_url="https://civ6-demo.tail1234.ts.net") as client:
            # 1. Health endpoint reports exact 6 compact read-only tools
            h_res = client.get("/health", headers=headers_host)
            assert h_res.status_code == 200
            h_data = h_res.json()
            assert set(h_data["tools"]) == COMPACT_ADVISOR_TOOL_NAMES
            assert h_data["oauth_enabled"] is True

            # 2. OAuth metadata discovery works (both RFC 8414 & RFC 9728 root + /mcp)
            meta = client.get("/.well-known/oauth-authorization-server", headers=headers_host)
            assert meta.status_code == 200
            meta_j = meta.json()
            assert meta_j["issuer"].rstrip("/") == "https://civ6-demo.tail1234.ts.net"
            assert meta_j["registration_endpoint"].endswith("/register")

            prm_mcp = client.get("/.well-known/oauth-protected-resource/mcp", headers=headers_host)
            assert prm_mcp.status_code == 200
            prm_root = client.get("/.well-known/oauth-protected-resource", headers=headers_host)
            assert prm_root.status_code == 200
            assert prm_root.json()["resource"].endswith("/mcp")

            # 2b. CORS preflight from gemini.google.com succeeds (no 403 Invalid Origin!)
            opt = client.options(
                "/mcp",
                headers={
                    **headers_host,
                    "Origin": "https://gemini.google.com",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "authorization, content-type",
                },
            )
            assert opt.status_code == 200
            assert opt.headers.get("access-control-allow-origin") == "https://gemini.google.com"

            # 3. Unauthenticated POST /mcp MUST be rejected with 401
            unauth = client.post(
                "/mcp",
                headers={**headers_host, "Accept": "application/json, text/event-stream"},
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            )
            assert unauth.status_code == 401

            # 4. DCR rejects non-Google redirect URI
            bad_reg = client.post(
                "/register",
                headers=headers_host,
                json={
                    "client_name": "Rogue",
                    "redirect_uris": ["https://evil.example.com/callback"],
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": "none",
                },
            )
            assert bad_reg.status_code == 400

            # 5. DCR accepts official Google Gemini redirect URI
            good_reg = client.post(
                "/register",
                headers=headers_host,
                json={
                    "client_name": "Gemini Custom App",
                    "redirect_uris": ["https://oauth-redirect.googleusercontent.com/r/civ6"],
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": "none",
                },
            )
            assert good_reg.status_code == 201
            client_id = good_reg.json()["client_id"]

            # 6. PKCE /authorize redirects to our local passcode consent page
            verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
            challenge = (
                base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
                .rstrip(b"=")
                .decode("ascii")
            )
            auth_res = client.get(
                "/authorize",
                headers=headers_host,
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": "https://oauth-redirect.googleusercontent.com/r/civ6",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": "xyz-state",
                },
                follow_redirects=False,
            )
            assert auth_res.status_code == 302
            login_url = auth_res.headers["location"]
            txn_id = parse_qs(urlparse(login_url).query)["txn"][0]

            # GET /oauth/login renders HTML consent form
            form_res = client.get(f"/oauth/login?txn={txn_id}", headers=headers_host)
            assert form_res.status_code == 200
            assert "oauth-redirect.googleusercontent.com" in form_res.text

            # 7. Brute-force lockout test from attacker IP (5 wrong tries -> 429!)
            for attempt in range(5):
                bad_login = client.post(
                    "/oauth/login",
                    headers={**headers_host, "X-Forwarded-For": "203.0.113.99"},
                    data={"txn": txn_id, "passcode": "wrong-pass"},
                    follow_redirects=False,
                )
                assert bad_login.status_code == (429 if attempt == 4 else 401)

            # 8. Legitimate user submits valid passcode -> receives 302 with code & state
            ok_login = client.post(
                "/oauth/login",
                headers={**headers_host, "X-Forwarded-For": "198.51.100.10"},
                data={"txn": txn_id, "passcode": "Civ6Secret!2026"},
                follow_redirects=False,
            )
            assert ok_login.status_code == 302
            cb_qs = parse_qs(urlparse(ok_login.headers["location"]).query)
            assert cb_qs["state"][0] == "xyz-state"
            code = cb_qs["code"][0]

            # 9. Exchange code + PKCE verifier at /token for Bearer access token
            tok_res = client.post(
                "/token",
                headers=headers_host,
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "code": code,
                    "redirect_uri": "https://oauth-redirect.googleusercontent.com/r/civ6",
                    "code_verifier": verifier,
                },
            )
            assert tok_res.status_code == 200
            access_token = tok_res.json()["access_token"]
            assert access_token

            # 10. Authenticated Streamable HTTP MCP tools/list & prompts/list over /mcp!
            mcp_headers = {
                **headers_host,
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            }
            init_res = client.post(
                "/mcp",
                headers=mcp_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "gemini-test", "version": "1.0"},
                    },
                },
            )
            assert init_res.status_code == 200
            assert "Civilization VI Advisor" in init_res.text

            list_res = client.post(
                "/mcp",
                headers=mcp_headers,
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            assert list_res.status_code == 200
            for tname in COMPACT_ADVISOR_TOOL_NAMES:
                assert tname in list_res.text
            assert '"readOnlyHint":true' in list_res.text.replace(" ", "")
            assert "end_turn" not in list_res.text

            prompts_res = client.post(
                "/mcp",
                headers=mcp_headers,
                json={"jsonrpc": "2.0", "id": 3, "method": "prompts/list", "params": {}},
            )
            assert prompts_res.status_code == 200
            assert "civ6_novice_advisor" in prompts_res.text

    def test_static_oauth_client_id_and_secret_both_post_and_basic_auth(self):
        """External clients providing static OAuth Client ID + Secret work via POST body AND Basic header."""
        app, provider, _ = build_streamable_http_app(
            profile="compact",
            host="127.0.0.1",
            port=8765,
            scheme="https",
            passcode="Pass!2026",
            client_id="civ6-ext-id",
            client_secret="SuperSecretKey!2026",
            enable_auth=True,
            allow_localhost_redirects=False,
            stateless_http=True,
        )
        assert provider is not None
        headers_host = {"Host": "127.0.0.1:8765"}

        with TestClient(app, base_url="https://127.0.0.1:8765") as client:
            for auth_style in ("post", "basic"):
                verifier = f"verifier-string-with-sufficient-entropy-{auth_style}-12345"
                challenge = (
                    base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
                    .rstrip(b"=")
                    .decode("ascii")
                )
                redir = f"https://oauth-redirect.googleusercontent.com/r/app-{auth_style}"

                # 1. /authorize accepts any whitelisted Google redirect path without prior DCR
                ar = client.get(
                    "/authorize",
                    headers=headers_host,
                    params={
                        "response_type": "code",
                        "client_id": "civ6-ext-id",
                        "redirect_uri": redir,
                        "code_challenge": challenge,
                        "code_challenge_method": "S256",
                        "state": f"st-{auth_style}",
                    },
                    follow_redirects=False,
                )
                assert ar.status_code == 302
                txn_id = parse_qs(urlparse(ar.headers["location"]).query)["txn"][0]

                # 2. Approve on /oauth/login
                lr = client.post(
                    "/oauth/login",
                    headers=headers_host,
                    data={"txn": txn_id, "passcode": "Pass!2026"},
                    follow_redirects=False,
                )
                assert lr.status_code == 302
                code = parse_qs(urlparse(lr.headers["location"]).query)["code"][0]

                # 3. Wrong secret MUST be rejected with 401
                bad_tok = client.post(
                    "/token",
                    headers=headers_host,
                    data={
                        "grant_type": "authorization_code",
                        "client_id": "civ6-ext-id",
                        "client_secret": "WRONG-SECRET",
                        "code": code,
                        "redirect_uri": redir,
                        "code_verifier": verifier,
                    },
                )
                assert bad_tok.status_code == 401

                # 4. Valid secret via POST body OR HTTP Basic Auth header succeeds!
                if auth_style == "post":
                    tok = client.post(
                        "/token",
                        headers=headers_host,
                        data={
                            "grant_type": "authorization_code",
                            "client_id": "civ6-ext-id",
                            "client_secret": "SuperSecretKey!2026",
                            "code": code,
                            "redirect_uri": redir,
                            "code_verifier": verifier,
                        },
                    )
                else:
                    b64 = base64.b64encode(b"civ6-ext-id:SuperSecretKey!2026").decode("ascii")
                    tok = client.post(
                        "/token",
                        headers={**headers_host, "Authorization": f"Basic {b64}"},
                        data={
                            "grant_type": "authorization_code",
                            "code": code,
                            "redirect_uri": redir,
                            "code_verifier": verifier,
                        },
                    )
                assert tok.status_code == 200, tok.text
                access_token = tok.json()["access_token"]
                assert access_token

                # 5. Token unlocks /mcp
                mr = client.post(
                    "/mcp",
                    headers={
                        **headers_host,
                        "Authorization": f"Bearer {access_token}",
                        "Accept": "application/json, text/event-stream",
                        "Content-Type": "application/json",
                    },
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                )
                assert mr.status_code == 200
                assert "get_turn_briefing" in mr.text
