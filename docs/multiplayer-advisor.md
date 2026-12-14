# Multiplayer Read-Only Advisor Mode & Desktop GUI Companion

`civ6-mcp` includes a **multi-source, read-only Advisor mode**, **multiplayer lobby safety guards**, and a **resizable, always-on-top Desktop GUI with an embedded interactive `agy` terminal**, designed specifically for playing Civilization VI multiplayer (LAN / Internet, as client or host) alongside friends.

![Civ 6 MCP Advisor Desktop GUI](images/advisor-gui.png)

---

## 1. Five Complementary Read-Only Data Channels

Instead of relying solely on FireTuner (`TCP :4318`), the advisor combines five independent read-only sources:

| Channel | Works in MP Client? | Requires FireTuner? | Requires Mod? | Best For |
|---------|---------------------|---------------------|---------------|----------|
| **1. Native Civ 6 Turn Logs** (`Logs/*.csv`, `GameCoreAppConfig.log`, `Lua.log`, `DiplomacyDeals.log`) | Yes (LAN & Internet) | No | No | Turn-by-turn empire yields, momentum trends, score breakdowns, combat logs, diplomacy, deals, boosts, governors, Great People, World Congress, and **half-flushed turn sync / waiting-on-humans status** |
| **2. Live Window Visual Capture** (`capture_game_screen`) | Yes (100% of lobbies) | No | No | Real-time visual map/terrain/frontline inspection & HUD region crops (`full`, `hud_overview`, `top_bar`, `leader_ribbon`, `minimap`, `unit_or_city_panel`, `notifications`, `center_map`) for multimodal LLMs (`agy` / Gemini / Claude) |
| **3. `.Civ6Save` AutoSave Headers** (`get_save_timeline`) | Yes (`Saves/Multi/auto`) | No | No | Game setup metadata (speed, map size, difficulty, era, ruleset) and turn save timeline |
| **4. Optional Client UI Observer Mod** (`mods/civ6_mcp_observer/`) | Yes (when UI mods enabled) | No | UI-only (`AffectsSavedGames=0`) | Exact real-time local cities, build queues, unit coordinates/moves, visible nearby threats (strictly fog-of-war safe), active turn state, and currently selected unit/city |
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
* **Embedded interactive `agy` terminal** — real PowerShell + ConPTY TTY supporting 24-bit color, Chinese IME, arrow keys, `/usage`, `/model`, `Ctrl+C` copy / `Ctrl+Shift+V` paste, live resize, and 1-click prompt buttons.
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

1. `get_advisor_sources(player=None)` — Probes all 5 channels and reports live status.
2. `get_mp_advisor_briefing(player=None, scope=None, recent_turns=5, match_id=None, turn=None)` — One-shot strategic briefing with trends, met rivals, diplomacy, turn-sync state, and automated warnings (honors active match/turn context or explicit `match_id`/`turn` time-travel).
3. `get_log_telemetry(category="stats", player=None, scope=None, recent_turns=5, match_id=None, turn=None)` — Drill into `stats`, `trends`, `scores`, `players`, `builds`, `combat`, `diplomacy`, `deals`, `trade`, `boosts`, `great_people`, `governors`, or `world_congress` at latest or any historical turn `T`.
4. `list_matches_and_turns()` — Lists the active advisor context, live match turn range, archived match snapshots, and grouped native `.Civ6Save` folders.
5. `switch_advisor_context(match_id=None, turn=None)` — Hot-swaps the shared active match (`"live"` or archived `match_id`) and target turn (`1..N`, or `0` to return to latest) in `active_context.json`.
6. `capture_game_screen(region="full", max_width=1440, include_ocr=False)` — Non-intrusively captures the verified Civ 6 process window and attaches an image for multimodal reasoning.
7. `get_save_timeline(mode="all", include_prev=False, limit=12)` — Parses `Saves/Multi` and `Saves/Single` `.Civ6Save` headers.
8. `get_observer_snapshot()` — Reads live `CIV6_MCP_OBS|` JSON snapshots from `Lua.log` when the optional UI Observer Mod is enabled.
