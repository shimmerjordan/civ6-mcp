# civ6-mcp

An MCP server that lets LLM agents play full games of Civilization VI.

Connect any MCP-compatible client — Claude Code, Codex, Gemini CLI, or your own — to a running Civ 6 game. The agent reads game state, moves units, manages cities, conducts diplomacy, and ends turns, all through the game's own rule-enforcing APIs. No cheats, no vision model required.

<!-- TODO: Add screenshot or GIF of agent playing -->

## Multiplayer Advisor & Voice Mentor (Fork Extension)

This fork adds two things for playing **multiplayer with friends** on Windows:

- **Civ 6 voice mentor (CivMentor)**: a Chinese-language mentor that answers out loud while you play, with one control panel for everything around it. Its guide below is in Chinese.
- **A read-only multiplayer advisor**: this MCP server in a read-only, fair-play mode that works as a client in a friend's game. The mentor and the `agy` advisor read the game through it; see [below](#read-only-multiplayer-advisor-mcp).

### 文明6 语音导师（控制面板）

联机时按住说话键提问，导师用语音实时回答，顺带讲解规则。模型、agy 顾问、对局归档、观察 Mod 和下载的工具都在同一个控制面板里管理。

![控制面板主页](docs/images/panel-home.png)

#### 安装

- **打包版（推荐）**：在装了 [uv](https://docs.astral.sh/uv/) 的电脑上，进仓库目录运行 `powershell -ExecutionPolicy Bypass -File packaging\mentor\build.ps1`，会生成 `dist\CivMentor\` 文件夹。把整个文件夹拷到打游戏的电脑上，双击里面的 `CivMentor.exe`。那台电脑不用装 Python。
- **源码版**：装好 uv，双击仓库根目录的 `CivMentor.bat`。它每次启动都会先运行 `uv sync --inexact --frozen --extra gui --extra mentor`，把缺的组件补上：第一次要等几分钟，之后几秒。拉了新代码也是直接双击。

两种方式的界面和功能一样。导师跟着面板走：面板窗口要一直开着，关掉面板导师也会停。

#### 使用流程

1. **主页 → 准备工作**：按每一项右边的按钮处理（填 key、下载语音识别模型等）。✗ 是必须处理的，! 是建议处理的。
2. **模型**：
   - 「接口与 key」：除了 OpenAI 官方接口，可以添加任意 OpenAI 兼容接口（硅基流动、DeepSeek、阿里云百炼、火山方舟、智谱、Kimi、OpenRouter，或者自己填地址）。填好接口地址和 key 后，点「读取模型列表」。思考强度的传法、每次请求额外带的参数和请求头在「高级」里。key 存在 Windows 凭据管理器，不写进配置文件。
   - 「各阶段用的模型」：快速回答、深度分析和回合提醒各有一串备选模型，从上到下依次尝试，前一个没有 key、没登录或出错时用下一个。每一行可以选接口、模型、思考强度和是否看图，Qoder CN 和 agy 也一样。点一行的「测试」，会用这一行的设置问一句话。
   - 最后点「保存模型设置」。如果导师正在运行，点左边的「立即重启」，新设置就会生效。
3. **观察 Mod**：点「一键安装」。朋友用「生成给朋友的安装包」做出的 zip，解压后双击 `Install-Mod.bat`。房主在主菜单「附加内容」里勾选这个 Mod，再建房间。不装 Mod 也能用，只是建议会笼统一些。Mod 更新后指纹会变，所有人要重新装同一份。
4. **进游戏**：
   - 按住**右 Alt**或**鼠标侧键 2** 说话，松开后导师马上开始想。按下后字幕显示「请说话……」，听到你的声音后变成「正在听你说……」；一直不变，就是麦克风没收到声音，可以在「设置 → 设备」或「工具」页点「测试麦克风」查一下。
   - 松开后，字幕在问题下面用一行显示导师正在做的几步（识别语音、读局势、问哪个模型）。每一步都在走秒，旁边写着这个模型平常要多久；模型边想边显示它最新的一句想法。
   - 导师在想或在说的时候再按一下说话键，就能打断，直接问新的问题。被打断的问题导师记着，可以接着补充。
   - 深度分析（「详细分析一下」「长期怎么规划」这类问题）想多久，在主页的「思考深度」里调：快、中（默认）、深。也可以对导师说「深度调快」，或者在游戏内面板里点。
   - 回答的最后一行写着数据来源，多数时候是 Mod 实时读到的游戏数据。装了 Mod 时，鼠标在地图格子上停一下，导师就知道你指的是哪块地；只有你问屏幕上的东西，或者指着东西问而导师不知道鼠标在哪时，才会截图。
   - 长回答在屏幕上留得更久；读得慢，可以在「设置 → 字幕」调慢阅读速度。
   - 麦克风和扬声器跟随 Windows 的默认设备：在 Windows 里换了（比如插上耳机），导师几秒内跟着换。说话键、声音和教学强度在「设置」页改。
5. **游戏内「局势速览」**：装了 Mod 后，游戏左上角那排按钮（科技树、市政、政体旁边）多一个顾问头像。点开后最上面两行是「局势」和「建议」：一句话说现在的处境，一句话说接下来先做什么。这两句按固定规则算，不经过导师。下面是本回合的速览：结束回合前要做的事、值得注意的问题（同类问题合成一行，城市全部列出）、每座城在造什么、城市附近看得见的敌军；按 Esc 关闭。点「请导师分析本回合」，导师用语音讲这回合该先做什么，字幕和控制面板里也有。「导师思考深度」的快、中、深三个按钮直接改深度，导师用语音确认。这两项要导师在这台电脑上运行。面板只显示你自己看得到的信息；文字是中文，游戏语言要设成中文。
6. **agy 顾问**（可选，需要装好 Antigravity 的 `agy` 命令并登录过一次）：点「启动 agy」，在内嵌的终端里和它对话，下面的快捷问题点一下就发过去。「保存并注册」会把只读的 civ6-mcp 注册到 agy，不用手动运行 `agy mcp add`。历史会话可以在终端里接着聊，也可以加备注、压缩、删除，或者按时间批量清理。
7. **对局**：这里能看到五个数据源的状态。点一下自己的名字，告诉导师和 agy 你是哪位玩家。可以归档当前对局，也可以让 agy 分析某个归档对局的某一回合；复盘时它看不到那一回合之后发生的事。
8. **组件**：下载的工具（语音识别模型约 230 MB、Qoder 命令行）默认放在程序旁边的 `tools` 文件夹。可以换到别的位置，已经下载的文件会一起移过去。

| 模型：各阶段用的模型 | agy 顾问 |
|---|---|
| ![模型页](docs/images/panel-models.png) | ![agy 顾问页](docs/images/panel-advisor.png) |

| 对局 | 组件 |
|---|---|
| ![对局页](docs/images/panel-matches.png) | ![组件页](docs/images/panel-components.png) |

各页面的详细说明见 [docs/multiplayer-advisor.md](docs/multiplayer-advisor.md)（第 4 节）；语音导师的设计、命令行 `civ-mentor` 和进度见 [docs/voice-mentor-plan.md](docs/voice-mentor-plan.md)。

### Read-only multiplayer advisor (MCP)

Playing as a client where FireTuner may be disabled? [docs/multiplayer-advisor.md](docs/multiplayer-advisor.md) covers:

- **Strict Read-Only Advisor Mode (`CIV_MCP_READ_ONLY=1`)** + **Fair-Play Fog-of-War Scoping (`CIV_MCP_LOG_SCOPE=fair`)**
- **5 Zero-Mod-Capable Read-Only Data Channels** (Native Civ 6 CSV/Turn Logs including Tech/Civic/Policy trees + mid-turn `UnitOperations.log` + City-State Envoys, **64KB-Framed `zlib` `.Civ6Save` Deep Unpacker** unlocking 100% of local cities & coordinates, **Zero-Mod Native `Lua.log` Live UI Event Miner**, Live Window Visual Capture + HUD Crops, Optional UI-Only Observer Mod, and MP-Aware FireTuner Probe)
- **Multiplayer Safety Guards** (waiting-on-humans `MP_WAITING` turn handling, skipping single-player `Network.SaveGame`, blocking accidental `Network.LeaveGame()` / kill / restart)
- **Match Archiving + Turn Time-Travel (`T1..N`)** shared with running agents through `active_context.json`, managed from the control panel's 对局 page
- **Compact 6-Tool Read-Only Profile (`--profile compact`) + Turn Cache + `civ6_novice_advisor` Prompt** — local `stdio` mode with serialized FireTuner lock (`asyncio.Lock`) and seamless Zero-Mod `.Civ6Save` / CSV / `Lua.log` fallback

## Capabilities

91 tools covering the full gameplay loop (including 15 read-only advisor tools — 6 compact novice/multiplayer coaching tools + 9 deep telemetry/save/screen tools — and the built-in `civ6_novice_advisor` prompt):

- **Units** — list, move, attack, fortify, found cities, build improvements, promote, upgrade
- **Cities** — inspect, set production, purchase units/buildings with gold, manage focus
- **Map** — explore terrain, resources, fog of war; get settle and district placement advice
- **Research** — browse tech and civic trees, set research targets
- **Diplomacy** — relationships, modifiers, delegations, embassies, alliances, peace deals
- **Trade** — propose and respond to deals, manage trade routes and destinations
- **Government** — swap policy cards, change governments, choose era dedications
- **Governors** — appoint, assign to cities, promote
- **Religion** — found pantheons and religions, select beliefs, track spread
- **Great People** — recruit, patronize, reject
- **World Congress** — vote on resolutions, manage diplomatic favor
- **Victory** — track progress across all victory conditions
- **Game lifecycle** — save, load, launch, restart, kill

Every turn, `end_turn` takes before/after snapshots and reports what happened: units damaged, cities grew, production completed, threats spotted near your cities.

## Quick start

### 1. Configure Civ 6

Enable the FireTuner debug interface and configure recommended settings:

| Setting | Value | Why |
|---------|-------|-----|
| **Tuner** | Enabled | Required — opens the TCP debug port the MCP server connects to. Disables achievements. |
| **Auto End Turn** | Disabled | The agent controls when turns end. Auto-end interferes with the blocker resolution flow. |
| **Windowed mode** | Recommended | Lets you watch the game while the agent plays. Required for OCR-based save loading. |

**Windows:** All three settings are available in the in-game Options menu. The Tuner setting appears as "Tuner (disables achievements)" under gameplay options.

**macOS:** The Tuner setting is not exposed in the menu. Edit `AppOptions.txt` directly and set `EnableTuner 1`:

```
~/Library/Application Support/Sid Meier's Civilization VI/Firaxis Games/Sid Meier's Civilization VI/AppOptions.txt
```

**Linux:** Same as macOS — edit `AppOptions.txt` directly and set `EnableTuner 1`:

```
~/.local/share/aspyr-media/Sid Meier's Civilization VI/AppOptions.txt
```

<details>
<summary><strong>Windows: additional setup</strong></summary>

**The Civ 6 SDK is optional.** Earlier versions of this guide said the tuner server ships with the SDK rather than the base game. A user has since reported a working connection on Windows/Steam build 1.0.12.68 with only the Tuner setting enabled and no SDK installed ([#20](https://github.com/lmwilki/civ6-mcp/issues/20)), so enabling the setting and restarting the game should be enough. This has not been checked on older builds — if the connection is refused with the setting enabled, installing the SDK is worth trying.

The SDK is only needed if you want Firaxis's own `FireTuner.exe` GUI. To install it:
1. In Steam, go to Library → filter by Tools
2. Find and install "Sid Meier's Civilization VI SDK"

**Important notes:**
- If you do install the SDK, keep `FireTuner.exe` (its GUI tool) closed while running civ6-mcp — the game only allows **one** tuner connection at a time
- Do **not** run from WSL — the network bridging between WSL2 and Windows is unreliable and the tuner server locks up after failed connections
- If the connection fails, **restart the game** — the tuner often hangs after a bad handshake and won't recover until the process is recycled
</details>

<details>
<summary><strong>Linux: additional notes</strong></summary>

- The **native Linux port** is required — the FireTuner debug interface is built into the native binary. Proton/Wine builds do not expose it.
- The game runs as a single `Civ6` process launched via Steam Linux Runtime (scout-on-soldier).
- GUI automation (OCR-based menu navigation) requires **X11**. On Wayland, the game typically runs under XWayland which should work, but a native X11 session is most reliable.
</details>

Restart Civ 6. The game will listen on TCP port 4318 for connections.

### 2. Install

```bash
git clone https://github.com/lmwilki/civ6-mcp.git
cd civ6-mcp
uv sync
```

For GUI automation features (screenshot, OCR-based menu navigation):

```bash
# macOS
uv pip install 'civ6-mcp[launcher-macos]'

# Windows (uses built-in Windows OCR — no external binaries needed)
uv pip install 'civ6-mcp[launcher-windows]'

# Linux (Ubuntu/Debian)
sudo apt install xdotool tesseract-ocr
uv pip install 'civ6-mcp[launcher-linux]'
```

### 3. Test the connection

With Civ 6 running and a game loaded:

```bash
uv run python scripts/test_connection.py
```

You should see a successful handshake, a list of Lua states (GameCore_Tuner, InGame, etc.), and the current turn number. If the script says no game is loaded, the connection works but the game is at the main menu — load a game and run it again.

### 4. Configure your MCP client

The server runs over stdio. Point your client at it:

<details>
<summary><strong>Claude Code</strong></summary>

The repo includes `.mcp.json` — detected automatically:

```bash
cd civ6-mcp
claude
```
</details>

<details>
<summary><strong>Claude Desktop</strong></summary>

Add to your config file:
- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Windows: `%APPDATA%\Claude\claude_desktop_config.json`

```json
{
  "mcpServers": {
    "civ6": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/civ6-mcp", "civ-mcp"]
    }
  }
}
```
</details>

<details>
<summary><strong>Codex</strong></summary>

Add to `.codex/config.toml` in the project root:

```toml
[mcp_servers.civ6]
command = "uv"
args = ["run", "--directory", "/path/to/civ6-mcp", "civ-mcp"]
```
</details>

<details>
<summary><strong>Gemini CLI</strong></summary>

Add to `.gemini/settings.json` in the project root:

```json
{
  "mcpServers": {
    "civ6": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/civ6-mcp", "civ-mcp"]
    }
  }
}
```
</details>

<details>
<summary><strong>Other MCP clients</strong></summary>

The server speaks stdio JSON-RPC:

```bash
uv run civ-mcp
```
</details>

### 5. Play

Load a game in Civ 6, connect your client, and try:

```
Play my Civ 6 game. Start by getting an overview, then check units and
cities, and play through the turn.
```

The agent will orient with `get_game_overview`, scan the map for threats, move units, set production and research, handle diplomacy, and end the turn.

### 6. Configuration

The server is configured through environment variables set in your MCP client's server entry. Anything that opens a network listener, kills the game process, or deletes files is off unless you ask for it.

| Variable | Default | Effect |
|----------|---------|--------|
| `CIV_MCP_ENABLE_WEB` | unset | Set to `1` to start the embedded read-only dashboard API (HTTP, `127.0.0.1:8000`). Unset, the server opens no listener. Nothing in this repository needs it. |
| `CIV_MCP_WEB_HOST` | `127.0.0.1` | Bind address for the dashboard API when it is enabled. The routes are unauthenticated — only set `0.0.0.0` on a network you trust. |
| `CIV_MCP_WEB_PORT` | `8000` | Port for the dashboard API when it is enabled. |
| `CIV_MCP_DISABLE_WEB` | unset | Set to `1` to keep the dashboard API off even when `CIV_MCP_ENABLE_WEB` is set. |
| `CIV_MCP_DISABLE_LUA` | unset | Set to remove the `run_lua` tool. |
| `CIV_MCP_AUTO_RECOVER` | unset | Set to `1` to let the server force-kill, relaunch and reload the game by itself: after 5 consecutive tool calls that cannot reach the game, and when `end_turn` detects a stuck AI turn. Unset, those cases return an explanation and leave the game alone; `restart_and_load` remains available as an explicit tool. The benchmark harness sets it. |
| `CIV_MCP_PRUNE_OLD_SAVES` | unset | `end_turn` writes a `0_MCP_NNNN` save each turn and keeps the newest eight. Unset, only saves written by the running server process are rotated; `0_MCP_*` saves from earlier sessions are left alone (delete them yourself when you no longer want them). Set to `1` to rotate across every `0_MCP_*` save in the save folder, and to delete them all when the server auto-boots a scenario (`CIV_MCP_SAVE_FILE`). The benchmark harness sets it. |
| `CIV_MCP_LINUX_SKIP_LUA_LOAD` | unset | Linux only. Set to `1` to make `load_game_save` skip the in-game Lua load and always use OCR menu navigation, as it did before. The benchmark harness sets it. |

Boolean switches treat `0`, `false`, `no`, `off` and empty as unset (except `CIV_MCP_DISABLE_LUA`, where any non-empty value counts).

The benchmark harness (`evals/civbench.py`) sets the opt-ins that unattended runs rely on. If you run unattended games through your own MCP client config instead, set `CIV_MCP_AUTO_RECOVER=1` and `CIV_MCP_PRUNE_OLD_SAVES=1` there.

## As a benchmark

Civilization VI is a compelling environment for evaluating LLM strategic reasoning. Games run 300+ turns with compounding decisions, incomplete information, and multiple competing objectives — a significant step up from single-turn or short-horizon tasks.

- **Multi-turn planning** — decisions compound over hundreds of turns with delayed payoffs
- **Incomplete information** — fog of war, hidden AI intentions, unexplored map
- **Resource management** — balancing gold, production, science, culture, faith, and military
- **Opponent modeling** — reading diplomatic signals, anticipating AI behavior
- **Strategic adaptation** — responding to threats, shifting priorities mid-game

The MCP interface provides a clean abstraction: the model receives narrated game state as text and responds with tool calls. All game rules are enforced by the engine. A companion web app lets you replay sessions turn by turn.

## How it works

```
Claude / Any MCP Client
    |  stdio (JSON-RPC)
    v
MCP Server (Python)    <- 70+ tools
    |
    |  Generates Lua code at runtime
    |  TCP :4318
    v
Civilization VI        <- Game is the TCP server
```

The server maintains a persistent TCP connection to Civ 6 via the FireTuner debug protocol. It generates Lua code, executes it inside the game's two Lua VMs (GameCore for reading state, InGame for issuing commands), parses the output, and returns narrated text to the LLM.

The repo includes an [AGENTS.md](AGENTS.md) playbook (symlinked as `CLAUDE.md` for Claude Code) with detailed instructions for agents: turn loop, combat, diplomacy, common pitfalls. See the [devlog](docs/devlog/) for the full development story, including reverse-engineering the FireTuner protocol and the many API quirks discovered along the way.

## Development

`uv sync` installs the dependency versions pinned in `uv.lock`, including the test tools. The unit tests do not need a running game:

```bash
uv run pytest
```

The scripts under `scripts/` named `test_*.py` are manual smoke tests that talk to a live game; pytest does not collect them.

## Requirements

- **macOS, Windows, or Linux** with Civilization VI (Steam version, Gathering Storm DLC)
- **Python 3.12+** with [uv](https://docs.astral.sh/uv/)
- An **MCP client** (Claude Code, Codex, Gemini CLI, or any MCP-compatible client)

## License

MIT
