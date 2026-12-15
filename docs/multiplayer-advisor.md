# Multiplayer Read-Only Advisor Mode & Desktop GUI Companion

`civ6-mcp` includes a **multi-source, read-only Advisor mode**, **multiplayer lobby safety guards**, and a **resizable, always-on-top Desktop GUI with an embedded interactive `agy` terminal**, designed specifically for playing Civilization VI multiplayer (LAN / Internet, as client or host) alongside friends.

![Civ 6 MCP Advisor Desktop GUI](images/advisor-gui.png)

---

## 1. Five Complementary Read-Only Data Channels

Instead of relying solely on FireTuner (`TCP :4318`), the advisor combines five independent read-only sources:

| Channel | Works in MP Client? | Requires FireTuner? | Requires Mod? | Best For |
|---------|---------------------|---------------------|---------------|----------|
| **1. Native Civ 6 Turn Logs** (`Logs/*.csv`, `UnitOperations.log`, `GameCoreAppConfig.log`, `DiplomacyDeals.log`) | Yes (LAN & Internet) | No | No | Turn-by-turn empire yields, momentum trends, score breakdowns, **tech/civic/policy trees with exact turns left** (`AI_Research.csv` / `AI_GovtPolicies.csv`), **live mid-turn unit roster & commands** (`UnitOperations.log`), **city-state envoys & suzerainties** (`Game_Influence.csv`), **era commemorations** (`DynamicEmpires.csv`), **religion & war weariness**, combat logs, diplomacy, deals, boosts, governors, Great People, World Congress, and **half-flushed turn sync / waiting-on-humans status** |
| **2. Live Window Visual Capture** (`capture_game_screen`) | Yes (100% of lobbies) | No | No | Visual supplement for hex terrain, tactical unit formations & HUD region crops (`full`, `hud_overview`, `top_bar`, `leader_ribbon`, `minimap`, `unit_or_city_panel`, `notifications`, `center_map`) |
| **3. `.Civ6Save` Deep Binary & Zlib Parser** (`inspect_save_file`, `get_save_timeline`) | Yes (`Saves/Multi/auto` & manual saves) | No | No | Exact binary turn number (including localized manual saves), local saving civilization/leader auto-pinning, game setup & active modes, and **64KB-framed `zlib` body decompression** unlocking **all 100% of local cities + `(x, y)` coordinates** fused with `City_BuildQueue.csv` (press `Ctrl+S` in-game anytime to refresh mid-turn!) |
| **4. Zero-Mod Native `Lua.log` + Optional UI Observer Mod** (`get_observer_snapshot`, `mods/civ6_mcp_observer/`) | Yes (100% Zero-Mod; Mod optional) | No | **No** for native `Lua.log` (optional `AffectsSavedGames=0` Mod) | **Zero-Mod**: live active trade routes & turns remaining, clicked city `(x, y)` hex coordinates, map script, landmarks, and active Steam Workshop UI mods; **Optional Mod**: real-time per-unit HP/moves & visible nearby enemy coordinates |
| **5. MP-Aware FireTuner Probe** (`TCP :4318`) | When allowed by lobby | Yes | No | Full structured `GameCore` / `InGame` queries when available |

---

## 2. Fair-Play Fog-of-War Scoping (`CIV_MCP_LOG_SCOPE`)

Because Civ 6 runs a deterministic lockstep simulation locally, native CSV logs in `%LOCALAPPDATA%\Firaxis Games\Sid Meier's Civilization VI\Logs` record all players. To keep friends' multiplayer games fair, the advisor defaults to **`fair`** scope:

* **`fair` (default)**:
  * Full stats, trends, boosts, governors, deals, combat, and confirmed local city builds for **your slot only**.
  * Public **HUD-ribbon equivalent** metrics (score, science/t, culture/t, gold, faith, techs, civics, tourism, favor) ONLY for civilizations you have **met** (plus co-op team allies).
  * Public global timelines (Great People & World Congress).
  * Masks unmet civilizations, opponents' private build queues, and unseen third-party battles.
* **`self`**: Strictly your own empire + global public events.
* **`all`**: Unfiltered telemetry (intended for post-game replay / review).

### Half-Flushed Multiplayer Turn Handling
In simultaneous multiplayer, Civ 6 flushes a player's `Player_Stats.csv` row only when that player ends their turn. When some players have already finished Turn `T` while others are still acting:
* The log reader automatically merges player IDs across matching turns and falls back per-civilization to each player's latest flushed row (tagged `[T{turn}]`) so neither your empire nor your co-op teammate ever disappears mid-turn.
* `get_mp_advisor_briefing`, `get_log_telemetry`, and the GUI status card report `Turn Sync` (e.g. whether you are still acting mid-turn or waiting on specific human players to finish Turn `T`).

---

## 3. Enabling Strict Read-Only Advisor Mode

Set `CIV_MCP_READ_ONLY=1` (or `CIV_MCP_ADVISOR_MODE=1`) in your MCP client config:

* Removes **all** mutating and destructive tools (`unit_action`, `city_action`, `end_turn`, `load_game_save`, `kill_game`, `restart_and_load`, `run_lua`, etc.) from the MCP tool registry.
* Disables background `PopupWatcher`, `CameraController`, `GameOverWatchdog`, and `_auto_boot` so the server never manipulates your UI or lobby connection.
* Optionally pin your slot in multi-human lobbies with `CIV_MCP_LOCAL_PLAYER` (accepts player ID, Steam nickname, or civilization name, e.g. `scythia` or `2`).

### Multiplayer Safety Guards (Even in Full Control Mode)
If you disable `CIV_MCP_READ_ONLY` to experiment with active gameplay commands in a multiplayer lobby:
* `end_turn` checks `GameConfiguration.IsAnyMultiplayer()` and `Players[me]:IsTurnActive()` via GameCore before submitting `ACTION_ENDTURN`, uses a responsive short poll window, and returns `MP_WAITING:` listing pending human players instead of falsely classifying human thinking time as an AI `HANG`.
* Single-player `Network.SaveGame` autosaves are automatically skipped in multiplayer.
* `load_save`, `load_game_save`, `load_save_from_menu`, `kill_game`, `restart_and_load`, and `CIV_MCP_AUTO_RECOVER` are blocked during live multiplayer sessions so an agent cannot trigger `Network.LeaveGame()` or disconnect you from the lobby.

---

## 4. Desktop Companion GUI (Windows)

The companion desktop app runs locally on `127.0.0.1` (random port + per-session token) using native **Edge WebView2 (`pywebview`) + Windows ConPTY (`pywinpty`) + vendored offline `xterm.js`**.

### Features
* **Freely resizable + Always-on-Top (`📌 置顶`) + Live Opacity slider (`45%–100%`)** — implemented via pure Win32 `SetWindowPos(..., SWP_ASYNCWINDOWPOS)` and `SetLayeredWindowAttributes` to float smoothly over Borderless Windowed Civ 6 with zero UI-thread freeze.
* **Dual-CLI Embedded Interactive Terminal (`⚡ agy` | `✨ Gemini`, Turbo mode by default)** — 1-click top-bar toggle between **Antigravity CLI (`agy --dangerously-skip-permissions`)** and **Official Gemini CLI (`gemini --yolo --skip-trust`, independent Google OAuth quota — zero `agy` quota spent!)**, backed by real PowerShell + ConPTY TTY with 24-bit color, Chinese IME, arrow keys, `/usage` or `/stats`, `/model`, `Ctrl+C` copy / `Ctrl+Shift+V` paste, live resize, and 1-click prompt buttons (including `✨ 委派给 Gemini 额度深度复盘` to offload heavy analysis from `agy` via MCP).
* **4-Tab Collapsible Management Sidebar**:
  1. **`⚔️ 顾问` (Advisor & Turn Time-Travel)** — hot-swap between the **Live Match** and any **Archived Match**, scrub the **Turn Slider (`◀` / slider / `▶` / `回到最新`)** across `T1..N` without restarting `agy` (shared via `active_context.json`), fire context-aware 1-click prompts, and monitor all 5 data channels + `agy` Pro quota.
  2. **`🗂️ 对局` (Match Archives & `.Civ6Save` Browser)** — snapshot the current live match's 18 key Civ 6 turn logs into `<data_dir>/matches/<match_id>/` before Civ 6 overwrites them on restart; rename, switch, or delete archives; browse native `.Civ6Save` folders grouped by campaign (`Multi/auto`, `Multi/auto/prev`, `Single/auto`, manual) with 1-click `看 T{N}` jump.
  3. **`💬 会话` (Historical `agy` Conversations)** — list, search, and sort saved `agy` sessions (`agy conversations list`), attach custom **alias / note / pinned flag / linked match** (stored in `session_meta.json`), resume any past session straight inside the embedded terminal (`agy --resume <id>`), and run per-session or batch `compact` / `clean`.
  4. **`⚙️ 设置` (Settings & Self-Managed Storage)** — toggle `CIV_MCP_READ_ONLY`, `fair`/`self`/`all` log scope, click auto-detected human chips to pin `CIV_MCP_LOCAL_PLAYER`, pick `agy` model/effort, sync straight to `agy mcp`, install the optional UI Observer Mod, and **manage local storage**:
     * Live disk usage breakdown across 6 buckets (archived matches, screen captures, ZIP exports, diary/telemetry/GUI logs, single-player `0_MCP_*` autosaves, and `agy` conversations).
     * **Custom data directory migration** (`CIV_MCP_DATA_DIR`, non-destructive copy + automatic MCP sync), **1-click ZIP backup export**, **Explorer folder shortcuts**, and **safe per-bucket cleanup** (never touches manual or multiplayer `.Civ6Save` files).

---

## 4.5 Match Archiving & Turn Time-Travel (`active_context.json`)

Because Civ 6 overwrites `Logs/*.csv` whenever the game restarts:
* Click **📦 一键归档当前对局** in the `🗂️ 对局` tab to preserve the 18 lightweight turn CSVs/logs (~30–500 KB, skipping 200 MB debug dumps) alongside game setup metadata.
* Switching the match or dragging the **Turn Slider** updates `<data_dir>/active_context.json`. Both `get_mp_advisor_briefing()` and `get_log_telemetry()` read this context dynamically — so the running `agy` agent immediately inspects **Turn `N`** (including fair-play fog-of-war met-civ filtering **as of Turn `N`**, without leaking later-turn discoveries or live FireTuner/save-header data!).
* You can also ask `agy` directly in chat: *"Switch to turn 35 of the archived match and analyze why our science slowed down"* — it will invoke `list_matches_and_turns()` and `switch_advisor_context(match_id=..., turn=35)`.

---

## 5. Deployment Tips & Troubleshooting (Windows + `agy` Pro)

1. **Install `uv` and `agy` CLI (PowerShell)**
   ```powershell
   # Install uv (or: python -m pip install -U uv)
   powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"

   # Install Antigravity CLI (agy)
   irm https://antigravity.google/cli/install.ps1 | iex
   ```
   Open a new terminal and run `agy` to complete Google OAuth sign-in with your **Google AI Pro** personal account. Verify with `agy login --status` and `agy usage`.

2. **Cloning when GitHub HTTPS resets**
   If direct HTTPS cloning to GitHub resets on your network, clone via SSH instead:
   ```powershell
   git clone git@github.com:shimmerjordan/civ6-mcp.git
   cd civ6-mcp
   ```

3. **Installing dependencies (including GUI extras)**
   ```powershell
   uv sync --extra gui
   ```
   > **Tip (`os error 32` on `civ-mcp.exe`):** If `agy` or your IDE currently has a background `civ-mcp.exe` process running, Windows may lock that file during `uv sync`. Either close the client holding `civ-mcp.exe` first, or install GUI packages directly into the venv without touching the executable:
   > ```powershell
   > uv pip install pywebview pywinpty
   > ```

4. **Registering `civ6` in `agy` (Read-Only Multiplayer Advisor Mode)**
   ```powershell
   agy mcp add --env CIV_MCP_READ_ONLY=1 --env CIV_MCP_LOG_SCOPE=fair civ6 -- uv run --directory F:\Games\civ6-mcp civ-mcp
   ```
   *(Replace `F:\Games\civ6-mcp` with your actual clone path. To pin your player slot in multi-human games, add `--env "CIV_MCP_LOCAL_PLAYER=your_nickname_or_civ"`, or configure it directly inside the GUI sidebar.)*

5. **Launching the Desktop GUI**
   * Double-click `scripts\launch_gui.bat` (uses `pythonw.exe` for a clean window with no background console; diagnostic logs go to `~/.civ6-mcp/gui.log`), or run:
     ```powershell
     .\.venv\Scripts\python.exe -m civ_mcp.gui
     ```

6. **Recommended Civ 6 Settings**
   * **Display Mode:** **Borderless Windowed** (`FullScreen 2`) — required so the always-on-top GUI can float above the game and `capture_game_screen` can grab frames cleanly.
   * **Auto End Turn:** **Disabled** (`AutoEndTurn 0`).
   * **Tuner (`EnableTuner`):** If you only use **Native Logs + Screen Capture + AutoSave Headers** in read-only advisor mode, you do **not** even need `EnableTuner 1` (Steam achievements stay enabled!). If you also want FireTuner (`4318`), enable Tuner in game options or set `EnableTuner 1` in `%LOCALAPPDATA%\Firaxis Games\Sid Meier's Civilization VI\AppOptions.txt`.
   * **Relocated Documents Folder (e.g., `E:\Documents` / OneDrive):** Automatically resolved via Windows Shell Folders registry — no manual path config required.

7. **Optional: Installing the Read-Only UI Observer Mod**
   If FireTuner is unavailable in your multiplayer lobby and you want exact per-city production queues and unit positions without screenshots:
   * Click **🧩 安装可选 UI 观测 Mod 到游戏目录** in the GUI sidebar, or manually copy `mods/civ6_mcp_observer` into `<Documents>\My Games\Sid Meier's Civilization VI\Mods\civ6_mcp_observer`.
   * Enable **Civ6 MCP Observer (Read-Only)** in Civ 6 → **Additional Content → Mods** (`AffectsSavedGames=0`, read-only `InGame` UI script).

---

## 6. Read-Only Advisor MCP Tools Reference

> **Structured-Data-First Workflow:** In Read-Only Advisor mode, the MCP server instructs agents (`agy` / Claude / Gemini) to **always call `get_mp_advisor_briefing` first** (fusing native CSV turn logs, decompressed `.Civ6Save` city/setup data, tech/civic/policy trees, `UnitOperations.log`, and Zero-Mod `Lua.log` live events), drill down via `get_log_telemetry` / `inspect_save_file`, and use `capture_game_screen` selectively for visual hex terrain and tactical formations.

1. `get_advisor_sources(player=None)` — Probes all 5 channels and reports live status.
2. `get_mp_advisor_briefing(player=None, scope=None, recent_turns=5, match_id=None, turn=None)` — One-shot strategic briefing fusing yields, momentum, **all local cities' build queues & ETAs** (via `.Civ6Save` + CSV), **active/next techs, civics & unlocked policies**, **active unit roster**, **city-state envoys & suzerainties**, **live `Lua.log` trade routes**, diplomacy, turn-sync state, and automated warnings.
3. `get_log_telemetry(category="stats", player=None, scope=None, recent_turns=5, match_id=None, turn=None)` — Drill into `stats`, `trends`, `scores`, `players`, `builds` (100% of local cities via `.Civ6Save` fusion), `research` (owned techs, active/next techs & civics with turns left, unlocked policies), `units` (live mid-turn `UnitOperations.log` roster & commands), `envoys` (city-state envoys & suzerain bonuses), `empire_extra` (era commemorations, pantheon/religion, war weariness), `combat`, `diplomacy`, `deals`, `trade`, `boosts`, `great_people`, `governors`, or `world_congress`.
4. `inspect_save_file(save_name=None, mode="all", player=None, scope=None)` — Decompresses the 64KB-framed `zlib` body and binary header of the newest (or named) `.Civ6Save` file (`AutoSave` or manual `Ctrl+S` quick-save) with zero Mod needed.
5. `list_matches_and_turns()` — Lists the active advisor context, live match turn range, archived match snapshots, and grouped native `.Civ6Save` folders.
6. `switch_advisor_context(match_id=None, turn=None)` — Hot-swaps the shared active match (`"live"` or archived `match_id`) and target turn (`1..N`, or `0` to return to latest) in `active_context.json`.
7. `capture_game_screen(region="full", max_width=1440, include_ocr=False)` — Non-intrusively captures the verified Civ 6 process window as a visual tactical supplement.
8. `get_save_timeline(mode="all", include_prev=False, limit=12)` — Parses `Saves/Multi` and `Saves/Single` `.Civ6Save` headers (including binary turn numbers on manual localized saves).
9. `get_observer_snapshot()` — Reads both Zero-Mod live `Lua.log` UI telemetry (trade routes, clicked city hexes, map script, UI mods) and optional `CIV6_MCP_OBS|` JSON snapshots.
10. `delegate_to_gemini_cli(prompt, include_briefing=True, categories=None, model=None, ...)` — Offloads heavy strategic analysis (multi-city build plans, tech/civic roadmaps, combat post-mortems) to the local official Gemini CLI (`gemini -p`) on Gemini CLI's independent OAuth quota while auto-injecting the fused Civ 6 briefing on stdin.

---

## 7. Connecting Official Gemini App ("Custom apps") & Dual-Transport Architecture

`civ-mcp` supports **dual northbound transports** and a **compact 6-tool read-only advisor profile** (`--profile compact`) so it works with BOTH local MCP hosts (`stdio`) AND the official **Gemini Web / Windows App (`Connected Apps → Custom apps`, requiring public HTTPS Streamable HTTP + OAuth 2.0)**:

### Compact 6-Tool Read-Only Profile (`--profile compact`) + `civ6_novice_advisor` Prompt
Every tool carries `readOnlyHint=True`, uses live FireTuner (TCP 4318, strictly serialized via global `asyncio.Lock` + turn-level memory cache) when available, seamlessly falls back to Zero-Mod `.Civ6Save` + CSV + `Lua.log` in multiplayer lobbies, and throws an explicit `ToolError` if Civ 6 is offline with no local logs:
1. `get_turn_briefing(force_refresh=False)` — Compact single-shot empire snapshot (<= 3,800 chars).
2. `get_cities_detail(force_refresh=False)` — Population, housing, amenities, yields, districts, remaining specialty district slots, build queues & governors.
3. `get_map_advisor_region(center_x=None, center_y=None, unit_id=None, radius=4, force_refresh=False)` — Fog-of-war-safe local hexes & settle/district placement hints.
4. `get_tech_civic_status(force_refresh=False)` — Active/next techs & civics, Eureka/Inspiration boosts, active government & policy cards.
5. `get_diplomacy_and_city_states(force_refresh=False)` — Met civ relations, surplus tradable luxury/strategic resources, city-state envoys & Suzerains.
6. `get_units_and_threats(force_refresh=False)` — Local units, builder charges/tasks, and visible nearby barbarians/threats.
* **Built-in MCP Prompt**: `civ6_novice_advisor` enforces a 3-part Chinese coaching structure (`Top 3 本回合行动指令` → `机制解释` → `未来 5～10 回合目标`).

### Mode A: Local `stdio` (Desktop MCP Clients / Gemini CLI / `agy`)
```powershell
# Recommended compact 6-tool read-only profile with UTF-8 stdio hygiene
$env:PYTHONUTF8 = "1"
uv run --no-sync --directory F:\Games\civ6-mcp civ-mcp --transport stdio --profile compact
```

### Mode B: External HTTPS + OAuth 2.0 (Client ID & Client Secret) via GUI
Double-click `scripts\launch_gui.bat` to open the Advisor Companion GUI (**⚙️ 设置 → 🔒 外部应用 MCP 服务**):
1. **Pick HTTPS mode**:
   - **🔒 本地 HTTPS（自签名证书）**: binds local/LAN IP + port (e.g. `https://127.0.0.1:8765/mcp` or `https://<LAN-IP>:8765/mcp`) with an auto-generated persisted certificate (`~/.civ6-mcp/certs/local-mcp.crt`) — zero public exposure.
   - **🌍 公网 HTTPS 域名**: required for **Google Cloud Gemini Custom Apps** (Google's cloud servers cannot reach private `127.0.0.1` / `192.168.x.x` IPs or trust self-signed certs); click **填 Tailscale** and run `tailscale funnel <port>` on demand during play.
2. **OAuth Client ID + Client Secret + Passcode**:
   - Auto-generated and persisted in the GUI (supports both `client_secret_post` and `Authorization: Basic`, plus RFC 7591 DCR).
   - Copy **Server URL**, **OAuth Client ID**, and **OAuth Client Secret** straight into your external Gemini app, then enter the **Passcode** on the `/oauth/login` approval page.
3. Click **▶ 保存并启动** → click **🩺 测连通** to verify live `/health`, OAuth metadata, 401 protection, and `/authorize` redirect. Closing the GUI cleanly stops the server.

### Mode C: CLI / Headless Launchers (`scripts\start_local_http_mcp.bat` / `scripts\start_gemini_http_mcp.bat`)
1. **Start the local OAuth-protected Streamable HTTP server** (defaults to `127.0.0.1:8765/mcp`, strict `compact` read-only profile, RFC 7591 Dynamic Client Registration restricted to `oauth-redirect.googleusercontent.com`, PKCE `S256`, local one-time passcode consent page, and 5-strike 15-minute brute-force lockout):
   ```powershell
   .\scripts\start_gemini_http_mcp.bat
   # or from PowerShell with custom options:
   .\scripts\start_gemini_http_mcp.ps1 -PublicUrl https://<your-node>.ts.net
   ```
2. **Expose port `8765` on demand during your gaming session** (press `Ctrl+C` when done):
   ```powershell
   # Tailscale Funnel (if Tailscale is installed)
   tailscale funnel 8765

   # Or Cloudflare Quick Tunnel
   cloudflared tunnel --url http://127.0.0.1:8765
   ```
3. **Add in Gemini App**: open **Connected Apps → Custom apps**, paste `https://<your-tunnel-domain>/mcp`, complete the OAuth login using the one-time passcode printed in your PowerShell window, and start chatting on your personal Gemini quota!

### Verifying Southbound FireTuner Concurrency (Milestone 1)
```powershell
.\.venv\Scripts\python.exe scripts\verify_southbound.py
```
Fires 10 concurrent read-only queries through `GameConnection._lock` to verify serialized TCP 4318 execution and <5s fault-tolerant offline/main-menu failure handling.
