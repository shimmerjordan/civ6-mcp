# Multiplayer Read-Only Advisor Mode & Control Panel

`civ6-mcp` includes a **multi-source, read-only Advisor mode** and **multiplayer lobby safety guards**, designed specifically for playing Civilization VI multiplayer (LAN / Internet, as client or host) alongside friends. On Windows, one **control panel** (`CivMentor.exe`, shared with the Chinese voice mentor) runs it all: an embedded interactive `agy` terminal, match archives with turn time-travel, model settings, the read-only observer mod and the downloaded tools (section 4).

![The control panel's agy advisor page](images/panel-advisor.png)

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
* `get_mp_advisor_briefing`, `get_log_telemetry`, and the data sources on the control panel's 对局 page report `Turn Sync` (e.g. whether you are still acting mid-turn or waiting on specific human players to finish Turn `T`).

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

## 4. Control Panel (Windows)

The advisor and the Chinese voice mentor share one control panel: `CivMentor.exe` (packaged; the target PC needs no Python) or `CivMentor.bat` (from source). It is a native **Edge WebView2** window (`pywebview`) talking to a loopback server on `127.0.0.1` (random port, a new token every start, Host/Origin checks). The `agy` terminal is a real **Windows ConPTY** (`pywinpty`) drawn by a vendored, offline **`xterm.js`**. The voice mentor runs as a child process of the panel, so closing the panel stops it.

The sidebar can pin the window on top (**窗口置顶**) and make it translucent (**不透明** 30%–100%), so the panel can float over Civ 6 in borderless windowed mode.

| Page | What it is for |
|---|---|
| **主页** | Setup checklist with a fix button on each item; turn, game data, your player, game window and mentor status; **思考深度**, how long deep analysis thinks (快 fast, 中 normal and the default, 深 deep, or 按模型页 to keep each model row's own effort; also by voice, e.g. 深度调快, or from the in-game panel); the conversation with the mentor (push-to-talk, typed questions, or the in-game panel's request). Holding the talk key or button shows **请说话…** in blue; once the mentor hears your voice it turns red, **正在听…**. Releasing it starts the answer at once: the answer shows a few short steps (recognising, reading the game, which model is asked and which one takes over when it fails) and, while the model reasons, its latest sentence; the caption over the game shows the same in one line. A step that runs longer than a second counts its seconds next to the model's usual time at this depth and how much it has reasoned; a CLI model that is still starting says so, and after 10 s the line suggests interrupting. Pressing the talk key while the mentor thinks or speaks stops it and listens again: the interrupted question stays in the conversation, so the next one can build on it. Under each answer: the model, seconds, depth, where the game data came from and the prompt-cache hits |
| **模型** | **接口与 key**: OpenAI, any OpenAI-compatible endpoint (presets for SiliconFlow, DeepSeek, DashScope, Volcano Ark, Zhipu, Kimi, OpenRouter, or a custom address) with its base URL, key (kept in Windows Credential Manager), proxy, how the effort is sent, extra request body / headers and model list; Qoder CN and `agy` with their CLIs. **各阶段用的模型**: for each stage (快速回答 fast answers, 深度分析 deep analysis, 回合提醒 turn briefings) an ordered fallback chain where every entry picks provider, model, effort and whether it gets the screenshot, with a per-row test. **语音识别**: local SenseVoice or a cloud endpoint |
| **设置** | Push-to-talk keys (record a key or a mouse side button), voice, audio devices, teaching level, subtitles (with a reading speed: an answer stays up 3 s plus its length at that speed, 6 to 90 s, and at least 6 s after the voice stops), game options. The mentor uses Windows' default microphone and speaker and follows a change within seconds (a headset plugged in, or a new default in Windows' Sound settings). It moves the speech that is playing over, and waits for the talk key to be released. Pinning a device is under **改用指定设备**. **测试麦克风** records a few seconds and shows the live level against the speech threshold, whether a voice was heard and what the local recogniser made of it (the mentor's own microphone and recogniser while it runs; the recording never leaves the PC) |
| **agy 顾问** | The embedded `agy` terminal with quick prompts, agy's settings, account and quota, saved conversations (below) |
| **对局** | The five data sources, which player you are, which match and turn the advisor reads, archived matches, save folders (section 4.5) |
| **观察 Mod** | Install or uninstall the read-only observer mod v2, check its fingerprint, build a zip for friends. The mod also adds the in-game **局势速览** panel (section 5, step 7) |
| **组件** | The tools folder (below), the SenseVoice download (official source or a mirror in China), the Qoder CN CLI (install, log in, list models), `agy` detection |
| **自检**, **工具**, **日志** | Health checks (missing Python components get an **安装组件** button when run from source); voice, microphone and latency tests, a desktop shortcut, folder shortcuts, storage (below), the briefing the mentor sends; logs |

![The models page: a fallback chain per stage](images/panel-models.png)

![Adding an OpenAI-compatible endpoint](images/panel-providers.png)

### The agy advisor page

* **启动 agy** starts `agy` in PowerShell on a ConPTY (24-bit colour, Chinese IME, `/usage`, `/model`, live resize) with the model, effort and permission mode from **agy 设置** (`turbo` by default). **只开终端** opens only the shell. Right-click copies the selection, or pastes when nothing is selected; `Ctrl+C` copies a selection and `Ctrl+Shift+V` pastes.
* The quick prompts send a ready-made question to the running agy; the first one asks for a briefing of the match and turn picked on the 对局 page.
* **保存并注册** registers civ6-mcp in agy (`agy mcp add`) with `CIV_MCP_READ_ONLY=1` (unless the tool profile is 全部工具), `CIV_MCP_LOG_SCOPE`, `CIV_MCP_LOCAL_PLAYER` and the data folder. The server it registers is the panel program itself (`CivMentor.exe mcp --profile <profile>`, or `python -m civ_mcp --profile <profile>` from source), so nothing else needs installing. Starting agy from the panel registers it again whenever these settings, or the program's location, have changed.
* **历史会话** lists agy's saved conversations (`agy conversations list`), sorted by time or size. Each one can be pinned, given a name and a note, linked to the match picked on the 对局 page, or continued in the terminal (`agy --resume <id>`). The selected ones can be compacted or deleted, or old ones cleaned by age while keeping the newest N.

### Tools folder and storage

* **Tools folder** (组件 page): everything the panel downloads (the SenseVoice model, about 230 MB, and Qoder's `qoderclicn.exe`) goes into one folder, by default `tools` next to the program (`dist\CivMentor\tools`, or the repository's `tools\` from source). Moving it moves what was already downloaded; the setting is `[tools] dir` in `mentor.toml`. Rebuilding the exe keeps `dist\CivMentor\tools`.
* **Storage** (工具 page): disk usage per bucket (archived matches, screen captures, exports, the mentor's logs and records, diary/telemetry logs, single-player `0_MCP_*` autosaves), cleanup of the buckets that are safe to clear (it never touches manual or multiplayer `.Civ6Save` files), a ZIP backup of match archives, conversation notes and settings, and moving the data folder (`CIV_MCP_DATA_DIR`: the data is copied, the old folder is left alone, and the panel uses the new one from its next start).

---

## 4.5 Match Archiving & Turn Time-Travel (`active_context.json`)

Because Civ 6 overwrites `Logs/*.csv` whenever the game restarts:
* Click **归档当前对局** on the control panel's **对局** page (optionally with a name) to preserve the 18 lightweight turn CSVs/logs (~30–500 KB, skipping 200 MB debug dumps) alongside game setup metadata into `<data_dir>/matches/<match_id>/`. Archives can be renamed, deleted, or opened with **分析这一局**; the same page lists the `.Civ6Save` folders grouped by campaign (`Multi/auto`, `Multi/auto/prev`, `Single/auto`, manual).
* Picking another match or turn under **agy 分析哪一局** (match list + turn slider + **回到最新**) updates `<data_dir>/active_context.json`. Both `get_mp_advisor_briefing()` and `get_log_telemetry()` read this context dynamically — so the running `agy` agent immediately inspects **Turn `N`** (including fair-play fog-of-war met-civ filtering **as of Turn `N`**, without leaking later-turn discoveries or live FireTuner/save-header data!).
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

3. **Installing the control panel**
   * **Packaged (no Python on the game PC):** on a PC with uv, run `powershell -ExecutionPolicy Bypass -File packaging\mentor\build.ps1` in the clone. Copy the whole `dist\CivMentor\` folder to the game PC.
   * **From source:** double-click `CivMentor.bat` in the clone. Every start, it first runs the command below, which installs whatever is missing: a few minutes the first time, seconds after that. If it fails, the panel still opens with what is installed, and its **自检** page lists the missing components with an **安装组件** button.
     ```powershell
     uv sync --inexact --frozen --extra gui --extra mentor
     ```
   > **Tip (`os error 32` on `civ-mcp.exe`):** If `agy` or your IDE has a background `civ-mcp.exe` running (from a civ6-mcp registered by hand as in step 4), Windows may lock that file during `uv sync`. Close the client holding it first. The panel's own registration runs `python -m civ_mcp`, which never locks `civ-mcp.exe`.

4. **Registering civ6-mcp in `agy` (Read-Only Multiplayer Advisor Mode)**
   On the panel's **agy 顾问** page, pick the tool profile (只读 = `readonly`, 只读精简 = `compact`, 全部工具 = `full`), the scope and your player, then click **保存并注册**. It runs `agy mcp add` for you (section 4), and starting agy from the panel registers it again whenever those settings change.

   To register by hand instead, for an `agy` you run outside the panel:
   ```powershell
   agy mcp add --env CIV_MCP_READ_ONLY=1 --env CIV_MCP_LOG_SCOPE=fair civ6 -- uv run --directory F:\Games\civ6-mcp civ-mcp
   ```
   *(Replace `F:\Games\civ6-mcp` with your actual clone path. To pin your player slot in multi-human games, add `--env "CIV_MCP_LOCAL_PLAYER=your_nickname_or_civ"`.)*

5. **Opening the control panel**
   * Packaged: double-click `CivMentor.exe` in the `CivMentor` folder (the 工具 page can put a shortcut on the desktop).
   * From source: double-click `CivMentor.bat`, or run `uv run civ-mentor gui`.
   * Logs: the 日志 page; on disk, `<data folder>\mentor\engine.log` (the mentor) and `gui-console.log` (the panel). The data folder is `~/.civ6-mcp` unless you moved it.

6. **Recommended Civ 6 Settings**
   * **Display Mode:** **Borderless Windowed** (`FullScreen 2`) — required so the always-on-top control panel can float above the game and `capture_game_screen` can grab frames cleanly.
   * **Auto End Turn:** **Disabled** (`AutoEndTurn 0`).
   * **Tuner (`EnableTuner`):** If you only use **Native Logs + Screen Capture + AutoSave Headers** in read-only advisor mode, you do **not** even need `EnableTuner 1` (Steam achievements stay enabled!). If you also want FireTuner (`4318`), enable Tuner in game options or set `EnableTuner 1` in `%LOCALAPPDATA%\Firaxis Games\Sid Meier's Civilization VI\AppOptions.txt`.
   * **Relocated Documents Folder (e.g., `E:\Documents` / OneDrive):** Automatically resolved via Windows Shell Folders registry — no manual path config required.

7. **Optional: Installing a Read-Only Observer Mod**
   If FireTuner is unavailable in your multiplayer lobby and you want exact per-city production queues and unit positions without screenshots:
   * **Observer mod v2 (for the voice mentor):** click **一键安装** on the panel's **观察 Mod** page (or `civ-mentor mod install`). It is generated from `src/civ_mcp/lua/` into `mods/civ6_mcp_observer_v2/` and checked read-only before every install. **生成给朋友的安装包** builds a zip with `Install-Mod.bat` for friends. Everyone installs the same fingerprint, and the host enables **Civ6 MCP Observer v2 (Read-Only)** under **Additional Content** before creating the lobby.
     * **In-game 局势速览 panel:** the mod adds an advisor button to the launch bar (next to the tech tree, civics and government buttons, the way the Quick Deals mod adds its own). It opens a panel with this turn's digest, worked out in UI Lua from what the local player can see. Two lines come first: **局势** (war and threats, city count, a gold deficit, the era score against the next threshold and how many turns the era has left) and **建议** (the two most pressing things to do, picked by fixed rules: threatened cities, what blocks the end of the turn, idle production, starvation, falling loyalty, a gold deficit, a coming dark age, banked faith or gold, amenities, housing, governor titles and envoys, wounded units, unit orders). They are rules, not the model: UI Lua cannot receive the mentor's text. Below them: yields, research and civic (the civic's turns come from the game's civics tree), era score, what blocks the end of the turn (the game's own notification text), notes grouped by kind with every city named (idle production, starvation, full housing, missing amenities, falling loyalty, unspent governor titles and envoys, negative gold), one line per city for all cities, wars and hostile units within 3 tiles of a city on plots the player can see, and a unit count. It refreshes on game events while open; Esc or the close button hides it. **请导师分析本回合** prints an `analyze_request` event to `Lua.log`: the mentor on the same PC re-reads the game (the mod refreshes its queries right after the request; the answer waits up to 6 s for the main sections) and answers by voice, in its caption and in the panel's conversation, routed to the deep-analysis models. UI Lua cannot receive anything back, so the answer never appears inside the game panel. The **导师思考深度** buttons 快, 中 and 深 print a `depth` event the same way; the mentor switches and confirms by voice. The buttons use the game's own text styles (`MainButton`, `ButtonLightWeight`, `ButtonLightweightSmall`).
     * **The tile under the mouse:** when the mouse rests on a map tile for 0.75 s, the mod prints a `cursor` frame with what the game's own plot tooltip shows: only the coordinates for an unexplored tile; otherwise terrain, feature, river, coast, a resource the player can see, improvement, district, wonder, owner, city and yields; units only on tiles in sight. So "how good is this tile" needs no screenshot. The mentor takes a screenshot only for questions about the screen itself, a pointing question when no tile is known, or when it has no game data at all, and every answer names its data source. The panel text is Chinese (it needs a Chinese game UI), and its UI setters (`SetText`, `SetHide`, `SetSizeX` on its own controls and the launch bar's backing, `LuaEvents.LaunchBar_Resize`) are allowed by exact text in the read-only lint; every game call stays a read.
   * **UI Observer Mod v1 (read by the `get_observer_snapshot` tool):** copy `mods/civ6_mcp_observer` by hand into `<Documents>\My Games\Sid Meier's Civilization VI\Mods\civ6_mcp_observer`, then enable **Civ6 MCP Observer (Read-Only)** in Civ 6 → **Additional Content → Mods** (`AffectsSavedGames=0`, read-only `InGame` UI script).

![The observer mod page](images/panel-mod.png)

---

## 6. Read-Only Advisor MCP Tools Reference

> **Structured-Data-First Workflow:** In Read-Only Advisor mode, the MCP server instructs local agents (`agy` / Claude) to **always call `get_mp_advisor_briefing` first** (fusing native CSV turn logs, decompressed `.Civ6Save` city/setup data, tech/civic/policy trees, `UnitOperations.log`, and Zero-Mod `Lua.log` live events), drill down via `get_log_telemetry` / `inspect_save_file`, and use `capture_game_screen` selectively for visual hex terrain and tactical formations.

1. `get_advisor_sources(player=None)` — Probes all 5 channels and reports live status.
2. `get_mp_advisor_briefing(player=None, scope=None, recent_turns=5, match_id=None, turn=None)` — One-shot strategic briefing fusing yields, momentum, **all local cities' build queues & ETAs** (via `.Civ6Save` + CSV), **active/next techs, civics & unlocked policies**, **active unit roster**, **city-state envoys & suzerainties**, **live `Lua.log` trade routes**, diplomacy, turn-sync state, and automated warnings.
3. `get_log_telemetry(category="stats", player=None, scope=None, recent_turns=5, match_id=None, turn=None)` — Drill into `stats`, `trends`, `scores`, `players`, `builds` (100% of local cities via `.Civ6Save` fusion), `research` (owned techs, active/next techs & civics with turns left, unlocked policies), `units` (live mid-turn `UnitOperations.log` roster & commands), `envoys` (city-state envoys & suzerain bonuses), `empire_extra` (era commemorations, pantheon/religion, war weariness), `combat`, `diplomacy`, `deals`, `trade`, `boosts`, `great_people`, `governors`, or `world_congress`.
4. `inspect_save_file(save_name=None, mode="all", player=None, scope=None)` — Decompresses the 64KB-framed `zlib` body and binary header of the newest (or named) `.Civ6Save` file (`AutoSave` or manual `Ctrl+S` quick-save) with zero Mod needed.
5. `list_matches_and_turns()` — Lists the active advisor context, live match turn range, archived match snapshots, and grouped native `.Civ6Save` folders.
6. `switch_advisor_context(match_id=None, turn=None)` — Hot-swaps the shared active match (`"live"` or archived `match_id`) and target turn (`1..N`, or `0` to return to latest) in `active_context.json`.
7. `capture_game_screen(region="full", max_width=1440, include_ocr=False)` — Non-intrusively captures the verified Civ 6 process window as a visual tactical supplement.
8. `get_save_timeline(mode="all", include_prev=False, limit=12)` — Parses `Saves/Multi` and `Saves/Single` `.Civ6Save` headers (including binary turn numbers on manual localized saves).
9. `get_observer_snapshot()` — Reads both Zero-Mod live `Lua.log` UI telemetry (trade routes, clicked city hexes, map script, UI mods) and optional `CIV6_MCP_OBS|` JSON snapshots.

---

## 7. Compact 6-Tool Read-Only Profile (`--profile compact`) & Southbound Verification

`civ-mcp` runs strictly as a local `stdio` MCP server (with Windows UTF-8 stream hygiene and rotating logs in `~/.civ6-mcp/logs/civ6-mcp.log`). In addition to full `readonly` mode, you can select `--profile compact` (`CIV_MCP_ADVISOR_PROFILE=compact`, or the 只读精简 tool profile on the control panel's agy 顾问 page) to expose only 6 high-density pure read-only advisor tools with turn-level memory caching:

1. `get_turn_briefing(force_refresh=False)` — Compact single-shot empire snapshot (<= 3,800 chars).
2. `get_cities_detail(force_refresh=False)` — Population, housing, amenities, yields, districts, remaining specialty district slots, build queues & governors.
3. `get_map_advisor_region(center_x=None, center_y=None, unit_id=None, radius=4, force_refresh=False)` — Fog-of-war-safe local hexes & settle/district placement hints.
4. `get_tech_civic_status(force_refresh=False)` — Active/next techs & civics, Eureka/Inspiration boosts, active government & policy cards.
5. `get_diplomacy_and_city_states(force_refresh=False)` — Met civ relations, surplus tradable luxury/strategic resources, city-state envoys & Suzerains.
6. `get_units_and_threats(force_refresh=False)` — Local units, builder charges/tasks, and visible nearby barbarians/threats.
* **Built-in MCP Prompt**: `civ6_novice_advisor` enforces a 3-part Chinese coaching structure (`Top 3 本回合行动指令` → `机制解释` → `未来 5～10 回合目标`).

### Verifying Southbound FireTuner Concurrency
```powershell
.\.venv\Scripts\python.exe scripts\verify_southbound.py
```
Fires 10 concurrent read-only queries through `GameConnection._lock` to verify serialized TCP 4318 execution and <5s fault-tolerant offline/main-menu failure handling.
