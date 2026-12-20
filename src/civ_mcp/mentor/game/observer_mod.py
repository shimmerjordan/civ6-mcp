"""Generator, read-only lint and installer for the observer mod, version 2.

The mod's queries are not written by hand: they are the same InGame read
queries the MCP tools send through FireTuner (``civ_mcp.lua``), so the
existing parsers and narrators read their output unchanged. Each query body
is wrapped in a function whose ``print`` parameter collects the lines; the
runtime then frames them into ``Lua.log`` (see ``observer_proto``).

Two passes keep the mod read-only and fair before anything is written:

* ``sanitize`` removes the one known write in a read query (the cities query
  clears a ghost production entry with ``RemoveAt``) and makes every
  ``Map.GetUnitsAt`` look only at plots the local player can see.
* ``lint_read_only`` rejects any call that could change game state, send a
  network message or reach outside the UI sandbox. A build that fails the
  lint writes nothing.

The victory-progress query is left out on purpose: it reads rivals' gold
and military figures that a human player does not see.

The mod also puts a button on the launch bar (next to the tech tree, civics
and government buttons, the way the Quick Deals mod adds its own) that opens
the 局势速览 panel: a one-line situation and a short-term suggestion from
fixed rules, then this turn's to-dos, cities and threats, all worked out in
Lua from the same player-visible data. Its 请导师分析本回合 button prints an
``analyze_request`` event and its 快/中/深 buttons a ``depth`` event; UI Lua
has no way to receive anything back, so the mentor answers by voice and in
its own caption. The panel's few UI setters go through helpers that the lint
allows by exact text (``RUNTIME_ALLOW``); every game call stays a read.

When the mouse rests on a map tile, the mod reports that tile as a
``fo|cursor`` frame with what the game's own plot tooltip shows the player
(nothing about unexplored tiles; units only on tiles in view), so the mentor
can answer "这块地怎么样" without a screenshot.
"""

from __future__ import annotations

import hashlib
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from civ_mcp import lua as lq

MOD_FOLDER = "civ6_mcp_observer_v2"
MOD_ID = "c3a7e2d4-8f61-4b0e-9d25-71f4a6b8e903"
MOD_NAME = "Civ6 MCP Observer v2 (Read-Only)"
CONTEXT = "Civ6McpObserverV2"
MODINFO_NAME = "civ6_mcp_observer_v2.modinfo"


@dataclass(frozen=True)
class QuerySpec:
    name: str
    builder: Callable[[], str]
    min_gap_s: float
    refresh_s: float
    # (event name, "me" when the event's first argument is a player id that
    # must be the local player, "any" otherwise)
    triggers: tuple[tuple[str, str], ...] = ()


CATALOG: tuple[QuerySpec, ...] = (
    QuerySpec(
        "overview",
        lq.build_overview_query,
        1.0,
        20.0,
        (
            ("ResearchChanged", "me"),
            ("CivicChanged", "me"),
            ("ResearchCompleted", "me"),
            ("CivicCompleted", "me"),
        ),
    ),
    QuerySpec(
        "notifications",
        lq.build_notifications_query,
        1.0,
        15.0,
        (("NotificationAdded", "me"), ("NotificationDismissed", "me")),
    ),
    QuerySpec(
        "cities",
        lq.build_cities_query,
        2.0,
        30.0,
        (
            ("CityProductionChanged", "me"),
            ("CityProductionCompleted", "me"),
            ("CityPopulationChanged", "me"),
            ("CityAddedToMap", "me"),
        ),
    ),
    QuerySpec(
        "units",
        lq.build_units_query,
        2.0,
        30.0,
        (
            ("UnitMoveComplete", "me"),
            ("UnitAddedToMap", "me"),
            ("UnitRemovedFromMap", "me"),
            ("UnitDamageChanged", "me"),
        ),
    ),
    QuerySpec(
        "trade_routes",
        lq.build_trade_routes_query,
        3.0,
        60.0,
        (("TradeRouteActivityChanged", "any"),),
    ),
    QuerySpec(
        "policies",
        lq.build_policies_query,
        2.0,
        120.0,
        (("GovernmentPolicyChanged", "me"), ("GovernmentChanged", "me")),
    ),
    QuerySpec(
        "governors",
        lq.build_governors_query,
        2.0,
        120.0,
        (("GovernorAppointed", "me"), ("GovernorPromoted", "me")),
    ),
    QuerySpec(
        "diplomacy",
        lq.build_diplomacy_query,
        5.0,
        120.0,
        (("DiplomacyDeclareWar", "any"), ("DiplomacyMakePeace", "any")),
    ),
    QuerySpec("resources", lq.build_empire_resources_query, 5.0, 120.0),
    QuerySpec("great_people", lq.build_great_people_query, 5.0, 120.0),
    QuerySpec("religion", lq.build_religion_status_query, 5.0, 120.0),
    QuerySpec(
        "city_states",
        lq.build_city_states_query,
        5.0,
        120.0,
        (("InfluenceGiven", "any"),),
    ),
)

# ---------------------------------------------------------------------------
# Sanitizing and linting
# ---------------------------------------------------------------------------

# Exact text replaced in query bodies. A replacement that no longer matches
# is harmless: the lint still rejects the write it was there to remove.
_REMOVALS = (
    (
        "pcall(function() bq:RemoveAt(0) end)",
        "-- (observer: ghost-entry cleanup removed, read-only)",
    ),
)

_DENY: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (label, re.compile(pattern))
    for label, pattern in (
        ("request call", r"\bRequest[A-Za-z]*\s*\("),
        (
            "state-changing method",
            r":\s*(?:Set|Change|Add|Remove|Clear|Grant|Kill|Destroy|Create|Make|Push|Pop|Insert|Delete|Finish|Activate|Promote|Upgrade|Found|Raze|Liberate|Disband|Move|Teleport|Attack|Recruit|Patronize|Reject|Spend|Purchase|Buy|Send|Respond|Accept|Decline|Close)[A-Za-z]*\s*\(",
        ),
        ("game setter", r"\bGame\s*\.\s*(?:Set|Change|Add|Remove)[A-Za-z]*\s*\("),
        (
            "UI action",
            r"\bUI\s*\.\s*(?:Request|Set|Select|Deselect|Look|Play|Close|Exit|Quit|Toggle|Refresh|Interface)[A-Za-z]*\s*\(",
        ),
        ("network", r"\bNetwork\s*\."),
        ("LuaEvents", r"\bLuaEvents\s*\."),
        ("GameEvents", r"\bGameEvents\s*\."),
        ("Events access", r"\bEvents\s*[.\[]"),
        ("ExposedMembers", r"\bExposedMembers\b"),
        ("diplomacy session", r"\bDiplomacyManager\s*\."),
        ("custom data", r"(?:Set|Write)(?:Custom)?(?:Data|Property)\s*\("),
        (
            "code loading",
            r"\b(?:loadstring|load|dofile|loadfile|require|include|setfenv|getfenv|rawset|setmetatable)\s*\(",
        ),
        ("io", r"\bio\s*\."),
        ("os", r"\bos\s*\.\s*(?:execute|remove|rename|exit|tmpname|getenv)\b"),
        ("debug library", r"\bdebug\s*\."),
    )
)

# The runtime may call exactly these otherwise-denied things. The c:Set...
# helpers only ever get this mod's own controls and the launch bar's backing;
# LaunchBar_Resize only re-lays out the HUD (the launch bar sends it itself).
RUNTIME_ALLOW = (
    "ContextPtr:SetHide(false)",
    "ContextPtr:SetUpdate(OnUpdate)",
    "ContextPtr:SetInputHandler(onInput, true)",
    "local ev = Events[evName]",
    "ev.Add(",
    "c:SetText(s)",
    "c:SetHide(h)",
    "c:SetSizeX(w)",
    "LuaEvents.LaunchBar_Resize(width)",
)


def strip_lua_comments(code: str) -> str:
    """Remove ``--`` and ``--[[ ]]`` comments; string literals are kept."""
    out: list[str] = []
    i, n = 0, len(code)
    while i < n:
        ch = code[i]
        if ch in "\"'":
            j = i + 1
            while j < n and code[j] != ch:
                if code[j] == "\\":
                    j += 1
                elif code[j] == "\n":
                    break
                j += 1
            out.append(code[i : j + 1])
            i = j + 1
            continue
        if ch == "[":
            m = re.match(r"\[(=*)\[", code[i:])
            if m:
                close = "]" + m.group(1) + "]"
                end = code.find(close, i + len(m.group(0)))
                end = n if end < 0 else end + len(close)
                out.append(code[i:end])
                i = end
                continue
        if code.startswith("--", i):
            m = re.match(r"--\[(=*)\[", code[i:])
            if m:
                close = "]" + m.group(1) + "]"
                end = code.find(close, i + len(m.group(0)))
                end = n if end < 0 else end + len(close)
                out.append("\n" * code.count("\n", i, end))
                i = end
                continue
            end = code.find("\n", i)
            i = n if end < 0 else end
            continue
        out.append(ch)
        i += 1
    return "".join(out)


@dataclass
class LintIssue:
    where: str
    line: int
    label: str
    text: str

    def __str__(self) -> str:
        return f"{self.where}:{self.line}: {self.label}: {self.text}"


def lint_read_only(
    code: str, *, where: str = "lua", allow: tuple[str, ...] = ()
) -> list[LintIssue]:
    stripped = strip_lua_comments(code)
    for item in allow:
        stripped = stripped.replace(item, " " * len(item))
    issues: list[LintIssue] = []
    for lineno, line in enumerate(stripped.splitlines(), start=1):
        for label, pattern in _DENY:
            m = pattern.search(line)
            if m:
                issues.append(LintIssue(where, lineno, label, line.strip()[:160]))
    return issues


def sanitize(body: str) -> str:
    for old, new in _REMOVALS:
        body = body.replace(old, new)
    return body.replace("Map.GetUnitsAt(", "civmcpObsUnitsAt(")


# ---------------------------------------------------------------------------
# Lua generation
# ---------------------------------------------------------------------------

_RUNTIME_HEAD = r"""-- Civ6 MCP Observer v2 -- generated by `civ-mentor mod build`.
-- Edit src/civ_mcp/mentor/game/observer_mod.py, not this file.
--
-- Read-only UI script for the local player. It reads what this player can
-- see and prints it to Lua.log, where the civ-mentor helper on the same PC
-- picks it up. It never calls Request*/Set*/Change* game functions, sends
-- no network messages and stores nothing in the save (AffectsSavedGames=0).
-- Its launch-bar button opens the 局势速览 panel, which shows the same
-- player-visible data and changes nothing but its own controls. It also
-- notes the map tile the mouse rests on, as the game's plot tooltip shows it.

local MARK = "CIV6_MCP_OBS|2|"
local CHUNK = 800
local TICK = 0.25
local HEARTBEAT = 5
local g_seq = 0
local g_run = 0
local g_clock = 0
local g_tickAcc = 0
local g_hbAcc = 0
local g_updates = 0
local g_seenUpdates = 0

local function esc(s)
    s = string.gsub(s, "~", "~t")
    s = string.gsub(s, "|", "~p")
    s = string.gsub(s, "\n", "~n")
    s = string.gsub(s, "\r", "~r")
    s = string.gsub(s, "%%", "~c")
    return s
end

local function kvSafe(s)
    s = string.gsub(tostring(s or ""), "[;=]", ",")
    return esc(s)
end

local function frame(kind, name, run, part, total, payload)
    g_seq = g_seq + 1
    print(MARK .. g_seq .. "|" .. kind .. "|" .. name .. "|" .. run .. "|" .. part .. "/" .. total .. "|" .. payload)
end

local function pieces(s)
    local out = {}
    local len = string.len(s)
    if len <= CHUNK then
        out[1] = s
        return out
    end
    local i = 1
    while i <= len do
        local j = i + CHUNK - 1
        if j >= len then
            j = len
        else
            local b = string.byte(s, j + 1)
            while j > i and b ~= nil and b >= 128 and b < 192 do
                j = j - 1
                b = string.byte(s, j + 1)
            end
        end
        out[#out + 1] = string.sub(s, i, j)
        i = j + 1
    end
    return out
end

local function emitText(kind, name, run, text)
    local ps = pieces(text)
    for k = 1, #ps do
        frame(kind, name, run, k, #ps, esc(ps[k]))
    end
end

local function jstr(s)
    s = tostring(s)
    s = string.gsub(s, "\\", "\\\\")
    s = string.gsub(s, "\"", "\\\"")
    s = string.gsub(s, "\n", "\\n")
    s = string.gsub(s, "\r", "\\r")
    s = string.gsub(s, "\t", "\\t")
    return "\"" .. s .. "\""
end

local function json(v)
    local t = type(v)
    if t == "nil" then return "null" end
    if t == "boolean" then return v and "true" or "false" end
    if t == "number" then
        if v ~= v or v == math.huge or v == -math.huge then return "0" end
        if math.floor(v) == v then return string.format("%.0f", v) end
        return string.format("%.2f", v)
    end
    if t == "string" then return jstr(v) end
    if t == "table" then
        local parts = {}
        if #v > 0 then
            for i = 1, #v do parts[#parts + 1] = json(v[i]) end
            return "[" .. table.concat(parts, ",") .. "]"
        end
        for k, x in pairs(v) do parts[#parts + 1] = jstr(k) .. ":" .. json(x) end
        return "{" .. table.concat(parts, ",") .. "}"
    end
    return "null"
end

local function event(name, data)
    frame("ev", name, 0, 1, 1, esc(json(data or {})))
end

local function focus(data)
    frame("fo", "focus", 0, 1, 1, esc(json(data or {})))
end

local function me()
    return Game.GetLocalPlayer()
end

local function isMe(pid)
    return pid ~= nil and pid == Game.GetLocalPlayer()
end

local function curTurn()
    local ok, t = pcall(function() return Game.GetCurrentGameTurn() end)
    if ok and t ~= nil then return t end
    return -1
end

-- Units on a plot, but only when the local player can see that plot.
local function civmcpObsUnitsAt(x, y)
    local vis = PlayersVisibility and PlayersVisibility[Game.GetLocalPlayer()]
    if vis ~= nil and not vis:IsVisible(x, y) then return nil end
    return Map.GetUnitsAt(x, y)
end

local QUERIES = {}
local ORDER = {}
"""

_RUNTIME_TAIL = r"""
local g_pending = {}
local g_isPending = {}
local g_lastRun = {}
local g_panelTick = nil -- set by the 局势速览 panel below

local function runQuery(name, reason)
    local q = QUERIES[name]
    if q == nil then return end
    g_run = g_run + 1
    local run = g_run
    local lines = {}
    local function collect(...)
        local n = select("#", ...)
        local parts = {}
        for i = 1, n do parts[i] = tostring((select(i, ...))) end
        local s = table.concat(parts, "\t")
        if s ~= "---END---" then lines[#lines + 1] = s end
    end
    local ok, err = pcall(q.fn, collect)
    g_lastRun[name] = g_clock
    frame("qb", name, run, 1, 1, "turn=" .. curTurn() .. ";reason=" .. kvSafe(reason))
    for i = 1, #lines do emitText("ql", name, run, lines[i]) end
    local tail = "n=" .. #lines
    if not ok then tail = tail .. ";err=" .. kvSafe(err) end
    frame("qe", name, run, 1, 1, tail)
end

local function want(name, reason)
    if QUERIES[name] == nil or g_isPending[name] then return end
    g_isPending[name] = true
    g_pending[#g_pending + 1] = { name, reason }
end

local function wantAll(reason)
    for _, name in ipairs(ORDER) do want(name, reason) end
end

local function step()
    for i = 1, #g_pending do
        local item = g_pending[i]
        local q = QUERIES[item[1]]
        local last = g_lastRun[item[1]]
        if last == nil or (g_clock - last) >= q.minGap then
            table.remove(g_pending, i)
            g_isPending[item[1]] = nil
            runQuery(item[1], item[2])
            return
        end
    end
end

local function refreshDue()
    for _, name in ipairs(ORDER) do
        local last = g_lastRun[name]
        if last == nil or (g_clock - last) >= QUERIES[name].refresh then want(name, "refresh") end
    end
end

local function heartbeat(reason)
    local pid = me()
    local active = 0
    pcall(function() if Players[pid]:IsTurnActive() then active = 1 end end)
    local mp = 0
    pcall(function() if GameConfiguration.IsAnyMultiplayer() then mp = 1 end end)
    local waiting = {}
    pcall(function()
        for _, p in ipairs(PlayerManager.GetAliveMajors()) do
            if p:IsHuman() and p:IsTurnActive() then waiting[#waiting + 1] = tostring(p:GetID()) end
        end
    end)
    frame("hb", "hb", 0, 1, 1, "v=2;turn=" .. curTurn() .. ";player=" .. tostring(pid) .. ";active=" .. active
        .. ";mp=" .. mp .. ";waiting=" .. table.concat(waiting, ",") .. ";pending=" .. #g_pending
        .. ";why=" .. kvSafe(reason))
end

local function players()
    local pid = me()
    local list = {}
    pcall(function()
        local dip = Players[pid]:GetDiplomacy()
        for _, p in ipairs(PlayerManager.GetAliveMajors()) do
            local id = p:GetID()
            local cfg = PlayerConfigurations[id]
            local entry = { id = id, human = p:IsHuman() }
            if p:IsHuman() and cfg ~= nil then entry.name = tostring(cfg:GetPlayerName() or "") end
            if id == pid or dip:HasMet(id) then
                if cfg ~= nil then entry.civ = Locale.Lookup(cfg:GetCivilizationShortDescription()) end
            end
            list[#list + 1] = entry
        end
    end)
    event("players", { me = pid, players = list })
end

local function unitFocus(pid, unitID, selected)
    if not isMe(pid) then return end
    if not selected then
        focus({ kind = "none" })
        return
    end
    local u = UnitManager.GetUnit(pid, unitID)
    if u == nil then return end
    local info = GameInfo.Units[u:GetType()]
    local data = {
        kind = "unit",
        id = unitID,
        type = info and info.UnitType or tostring(u:GetType()),
        name = Locale.Lookup(u:GetName()),
        x = u:GetX(),
        y = u:GetY(),
        hp = u:GetMaxDamage() - u:GetDamage(),
        moves = u:GetMovesRemaining(),
        max_moves = u:GetMaxMoves(),
    }
    pcall(function() data.charges = u:GetBuildCharges() end)
    focus(data)
end

local function cityFocus(pid, cityID, selected)
    if not isMe(pid) then return end
    if not selected then
        focus({ kind = "none" })
        return
    end
    local c = CityManager.GetCity(pid, cityID)
    if c == nil then return end
    local producing = ""
    pcall(function()
        local h = c:GetBuildQueue():GetCurrentProductionTypeHash()
        if h ~= nil and h ~= 0 then
            local row = GameInfo.Units[h] or GameInfo.Buildings[h] or GameInfo.Districts[h] or GameInfo.Projects[h]
            if row ~= nil then producing = row.UnitType or row.BuildingType or row.DistrictType or row.ProjectType or "" end
        end
    end)
    focus({ kind = "city", id = cityID, name = Locale.Lookup(c:GetName()), x = c:GetX(), y = c:GetY(),
        pop = c:GetPopulation(), producing = producing })
end

-- The tile under the mouse, once the mouse has rested on it for a moment.
-- It holds what the game's own plot tooltip shows: nothing about tiles the
-- player has not explored, only resources the player can see, and units only
-- on tiles in view.
local CURSOR_DWELL = 0.75
local CURSOR_RESEND = 60
local CURSOR_MAX_UNITS = 6
local g_cursorPlot = -1
local g_cursorSince = 0
local g_cursorSent = -1
local g_cursorSentAt = 0

local function rowName(row)
    if row == nil then return nil end
    local ok, s = pcall(function() return Locale.Lookup(row.Name) end)
    if ok and s ~= nil then return tostring(s) end
    return tostring(row.Name)
end

local function ownerName(pid, owner)
    if owner == pid then return "你" end
    local name = nil
    pcall(function() if Players[owner]:IsBarbarian() then name = "蛮族" end end)
    if name ~= nil then return name end
    pcall(function()
        if Players[pid]:GetDiplomacy():HasMet(owner) then
            name = tostring(Locale.Lookup(PlayerConfigurations[owner]:GetCivilizationShortDescription()))
        end
    end)
    return name or "还没见过的文明"
end

local function plotInfo(plotID)
    local pid = me()
    local plot = Map.GetPlotByIndex(plotID)
    local vis = PlayersVisibility[pid]
    if plot == nil or vis == nil then return nil end
    local x, y = plot:GetX(), plot:GetY()
    local data = { x = x, y = y }
    if not vis:IsRevealed(x, y) then
        data.seen = false
        return data
    end
    data.visible = vis:IsVisible(x, y) == true
    pcall(function() data.terrain = rowName(GameInfo.Terrains[plot:GetTerrainType()]) end)
    pcall(function() data.feature = rowName(GameInfo.Features[plot:GetFeatureType()]) end)
    pcall(function() if plot:IsRiver() then data.river = true end end)
    pcall(function() if plot:IsCoastalLand() then data.coast = true end end)
    pcall(function()
        local row = GameInfo.Resources[plot:GetResourceType()]
        if row ~= nil and Players[pid]:GetResources():IsResourceVisible(row.Hash) then data.resource = rowName(row) end
    end)
    pcall(function() data.improvement = rowName(GameInfo.Improvements[plot:GetImprovementType()]) end)
    pcall(function() if plot:IsImprovementPillaged() then data.pillaged = true end end)
    pcall(function() data.district = rowName(GameInfo.Districts[plot:GetDistrictType()]) end)
    pcall(function() data.wonder = rowName(GameInfo.Buildings[plot:GetWonderType()]) end)
    pcall(function()
        local owner = plot:GetOwner()
        if owner ~= nil and owner >= 0 then data.owner = ownerName(pid, owner) end
    end)
    pcall(function()
        local c = Cities.GetPlotPurchaseCity(plot)
        if c ~= nil then data.city = tostring(Locale.Lookup(c:GetName())) end
    end)
    pcall(function()
        local ys = {}
        for row in GameInfo.Yields() do
            local v = plot:GetYield(row.Index)
            if v ~= nil and v > 0 then ys[#ys + 1] = rowName(row) .. " " .. v end
        end
        if #ys > 0 then data.yields = table.concat(ys, "、") end
    end)
    pcall(function()
        local units = civmcpObsUnitsAt(x, y)
        if units == nil then return end
        local list, more = {}, 0
        for u in units:Units() do
            if #list < CURSOR_MAX_UNITS then
                local hp = u:GetMaxDamage() - u:GetDamage()
                list[#list + 1] = ownerName(pid, u:GetOwner()) .. "的" .. (rowName(GameInfo.Units[u:GetType()]) or "单位")
                    .. "（生命 " .. hp .. "）"
            else
                more = more + 1
            end
        end
        if more > 0 then list[#list + 1] = "另有 " .. more .. " 个单位" end
        if #list > 0 then data.units = list end
    end)
    return data
end

local function cursorTick()
    local overWorld = true
    pcall(function() overWorld = UIManager:GetMouseOverWorld() ~= false end)
    if not overWorld then return end -- over a panel: keep the last tile
    local id = UI.GetCursorPlotID()
    if id == nil or id < 0 then return end
    if id ~= g_cursorPlot then
        g_cursorPlot = id
        g_cursorSince = g_clock
        return
    end
    if g_clock - g_cursorSince < CURSOR_DWELL then return end
    if id == g_cursorSent and g_clock - g_cursorSentAt < CURSOR_RESEND then return end
    g_cursorSent = id
    g_cursorSentAt = g_clock
    local data = plotInfo(id)
    if data ~= nil then frame("fo", "cursor", 0, 1, 1, esc(json(data))) end
end

local function OnUpdate(dt)
    if type(dt) ~= "number" then dt = TICK end
    g_updates = g_updates + 1
    g_clock = g_clock + dt
    g_tickAcc = g_tickAcc + dt
    g_hbAcc = g_hbAcc + dt
    if g_hbAcc >= HEARTBEAT then
        g_hbAcc = 0
        pcall(heartbeat, "timer")
        pcall(refreshDue)
    end
    if g_tickAcc >= TICK then
        g_tickAcc = 0
        pcall(step)
        pcall(cursorTick)
        if g_panelTick ~= nil then pcall(g_panelTick) end
    end
end

local function on(evName, fn)
    local ev = Events[evName]
    local kind = type(ev)
    if kind ~= "table" and kind ~= "userdata" then return end
    if ev.Add == nil then return end
    ev.Add(function(...) pcall(fn, ...) end)
end
@@PANEL@@
local function Initialize()
    pcall(function() ContextPtr:SetHide(false) end)
    pcall(function() ContextPtr:SetUpdate(OnUpdate) end)
    on("LocalPlayerTurnBegin", function()
        event("turn_begin", { turn = curTurn() })
        heartbeat("turn_begin")
        wantAll("turn_begin")
    end)
    on("LocalPlayerTurnEnd", function()
        event("turn_end", { turn = curTurn() })
        heartbeat("turn_end")
    end)
    on("TurnBegin", function(turn) event("game_turn", { turn = turn }) end)
    on("LoadGameViewStateDone", function()
        players()
        heartbeat("loaded")
        wantAll("loaded")
    end)
    on("DiplomacyDeclareWar", function(a, b)
        if isMe(a) or isMe(b) then event("war", { from = a, to = b }) end
    end)
    on("DiplomacyMakePeace", function(a, b)
        if isMe(a) or isMe(b) then event("peace", { a = a, b = b }) end
    end)
    on("UnitSelectionChanged", function(pid, unitID, i, j, k, selected) unitFocus(pid, unitID, selected) end)
    on("CitySelectionChanged", function(pid, cityID, i, j, k, selected) cityFocus(pid, cityID, selected) end)
    -- If the context's update callback is not ticking, game events drive the queue instead.
    on("GameCoreEventPublishComplete", function()
        if g_updates == g_seenUpdates then
            g_clock = g_clock + TICK
            g_hbAcc = g_hbAcc + TICK
            if g_hbAcc >= HEARTBEAT then
                g_hbAcc = 0
                heartbeat("fallback")
                refreshDue()
            end
            step()
            pcall(cursorTick)
            if g_panelTick ~= nil then g_panelTick() end
        end
        g_seenUpdates = g_updates
    end)
@@TRIGGERS@@
    pcall(panelInit)
    pcall(players)
    pcall(heartbeat, "init")
    wantAll("init")
end

Initialize()
"""

# The 局势速览 panel (inserted at @@PANEL@@, linted with the runtime).
_PANEL_LUA = r"""
-- ===========================================================================
-- 局势速览: a launch-bar button and a panel with this turn's digest.
-- Everything shown is what the local player can see anyway: their own
-- empire, their notifications and units on plots they can see. The only
-- setters are the ui* helpers, used on this mod's controls and on the launch
-- bar's backing when the button is added. The 局势/建议 lines at the top
-- come from fixed rules over the same data. 请导师分析本回合 and the
-- 思考深度 buttons print a request for the civ-mentor helper on this PC; the
-- answer comes as speech and in the mentor's caption (nothing can be sent
-- back into the game).
-- ===========================================================================
local DIGEST_RADIUS = 3
local ASK_GAP = 8
local DEPTH_GAP = 3
local RICH_GOLD = 400
local RICH_FAITH = 200
local STATUS_DEFAULT = "只显示你自己看得到的信息。局势和建议按固定规则算出；想听导师细说，点“请导师分析本回合”。"
local g_launch = nil
local g_panelOpen = false
local g_panelDirty = false
local g_panelAt = -1000
local g_askAt = nil
local g_depthAsked = nil
local g_depthAt = nil
local g_rowsByHash = nil

local DEPTH_BUTTONS = {
    { level = "fast", label = "快", id = "DepthFast" },
    { level = "normal", label = "中", id = "DepthNormal" },
    { level = "deep", label = "深", id = "DepthDeep" },
}

-- End-turn blockers in the few words the advice uses. The unit chores
-- (third field) come up every turn, so they only count when nothing else does.
local BLOCK_ACTIONS = {
    { "ENDTURN_BLOCKING_RESEARCH", "选科技" },
    { "ENDTURN_BLOCKING_CIVIC", "选市政" },
    { "ENDTURN_BLOCKING_PRODUCTION", "给城市选生产" },
    { "ENDTURN_BLOCKING_FILL_CIVIC_SLOT", "填满政策卡槽" },
    { "ENDTURN_BLOCKING_CONSIDER_GOVERNMENT_CHANGE", "看看要不要换政体" },
    { "ENDTURN_BLOCKING_PANTHEON", "选万神殿" },
    { "ENDTURN_BLOCKING_RELIGION", "创立宗教" },
    { "ENDTURN_BLOCKING_BELIEF", "选宗教信条" },
    { "ENDTURN_BLOCKING_GOVERNOR_APPOINTMENT", "任命总督" },
    { "ENDTURN_BLOCKING_GOVERNOR_PROMOTION", "升级总督" },
    { "ENDTURN_BLOCKING_GOVERNOR_IDLE", "给闲着的总督安排城市" },
    { "ENDTURN_BLOCKING_GIVE_INFLUENCE_TOKEN", "派使者" },
    { "ENDTURN_BLOCKING_CLAIM_GREAT_PERSON", "招募伟人" },
    { "ENDTURN_BLOCKING_COMMEMORATION_AVAILABLE", "选时代纪念" },
    { "ENDTURN_BLOCKING_CONSIDER_RAZE_CITY", "决定占下的城市留还是烧" },
    { "ENDTURN_BLOCKING_CONSIDER_DISLOYAL_CITY", "处理不忠诚的城市" },
    { "ENDTURN_BLOCKING_WORLD_CONGRESS_SESSION", "在世界议会投票" },
    { "ENDTURN_BLOCKING_WORLD_CONGRESS_LOOK", "看世界议会的结果" },
    { "ENDTURN_BLOCKING_EMERGENCY_NEEDS_ATTENTION", "处理紧急状况" },
    { "ENDTURN_BLOCKING_ARTIFACT", "选文物" },
    { "ENDTURN_BLOCKING_SPY_CHOOSE_ESCAPE_ROUTE", "给间谍选逃跑路线" },
    { "ENDTURN_BLOCKING_SPY_CHOOSE_DRAGNET_PRIORITY", "给间谍选重点" },
    { "ENDTURN_BLOCKING_UNIT_PROMOTION", "给单位升级", true },
    { "ENDTURN_BLOCKING_UNITS", "给单位下命令", true },
    { "ENDTURN_BLOCKING_UNIT_NEEDS_ORDERS", "给单位下命令", true },
    { "ENDTURN_BLOCKING_STACKED_UNITS", "分开叠在一起的单位", true },
}

-- City problems, one line per kind in 值得注意.
local NOTE_KINDS = {
    { "noprod", "没有在生产" },
    { "starving", "缺粮，人口会减少" },
    { "loyalty", "忠诚度在下降" },
    { "amenity", "宜居度不够" },
    { "housing", "住房满了，长人会变慢" },
}

local function uiText(c, s) if c ~= nil then c:SetText(s) end end
local function uiHide(c, h) if c ~= nil then c:SetHide(h) end end
local function uiWidth(c, w) if c ~= nil then c:SetSizeX(w) end end

local function try(fn, default)
    local ok, v = pcall(fn)
    if ok and v ~= nil then return v end
    return default
end

local function loc(row)
    if row == nil then return "?" end
    return tostring(try(function() return Locale.Lookup(row.Name) end, row.Name))
end

local function num(v)
    local n = tonumber(v) or 0
    if math.abs(n) < 0.05 then return "0" end
    return (string.gsub(string.format("%.1f", n), "%.0$", ""))
end

local function signed(v)
    local n = tonumber(v) or 0
    if n >= 0.05 then return "+" .. num(n) end
    return num(n)
end

local function red(s) return "[COLOR_Civ6Red]" .. s .. "[ENDCOLOR]" end
local function tag(s) return "[COLOR:ResGoldLabelCS]" .. s .. "[ENDCOLOR]" end
local function head(s) return tag("【" .. s .. "】") end

local function civName(pid)
    return tostring(try(function()
        return Locale.Lookup(PlayerConfigurations[pid]:GetCivilizationShortDescription())
    end, "玩家" .. tostring(pid)))
end

-- "A、B", or past `most` names "A、B 等 5 座城".
local function joinNames(list, most)
    if #list <= most then return table.concat(list, "、") end
    local first = {}
    for i = 1, most do first[i] = list[i] end
    return table.concat(first, "、") .. " 等 " .. #list .. " 座城"
end

local function productionRow(hash)
    if g_rowsByHash == nil then
        g_rowsByHash = {}
        for _, t in ipairs({ "Units", "Buildings", "Districts", "Projects" }) do
            pcall(function()
                for row in GameInfo[t]() do g_rowsByHash[row.Hash] = row end
            end)
        end
    end
    return g_rowsByHash[hash]
end

-- What still blocks the end of the turn, in the game's own words.
local function blockers(pid)
    local lines, types, seen = {}, {}, {}
    pcall(function()
        for _, nid in ipairs(NotificationManager.GetList(pid) or {}) do
            local e = NotificationManager.Find(pid, nid)
            if e ~= nil and not e:IsDismissed() then
                local bt = e:GetEndTurnBlocking()
                if bt ~= nil and bt ~= 0 then
                    types[bt] = true
                    local msg = tostring(e:GetMessage() or "")
                    if msg ~= "" and not seen[msg] then
                        seen[msg] = true
                        lines[#lines + 1] = msg
                    end
                end
            end
        end
    end)
    return lines, types
end

local function blocking(types, ...)
    if EndTurnBlockingTypes == nil then return false end
    for _, name in ipairs({ ... }) do
        local v = EndTurnBlockingTypes[name]
        if v ~= nil and types[v] then return true end
    end
    return false
end

-- The blockers as short chores: the main ones and the unit ones.
local function blockActions(types)
    local main, units, seen = {}, {}, {}
    if EndTurnBlockingTypes == nil then return main, units end
    for _, item in ipairs(BLOCK_ACTIONS) do
        local v = EndTurnBlockingTypes[item[1]]
        if v ~= nil and types[v] and not seen[item[2]] then
            seen[item[2]] = true
            if item[3] then units[#units + 1] = item[2] else main[#main + 1] = item[2] end
        end
    end
    return main, units
end

-- Turns left on the civic being studied. The game's civics tree asks
-- GetTurnsToProgressCivic; the other two ways are fallbacks.
local function civicTurns(culture, idx)
    local t = tonumber(try(function() return culture:GetTurnsToProgressCivic(idx) end, nil)) or -1
    if t <= 0 then t = tonumber(try(function() return culture:GetTurnsLeftOnCurrentCivic() end, nil)) or -1 end
    if t <= 0 then
        t = tonumber(try(function()
            local rate = culture:GetCultureYield()
            if rate <= 0 then return nil end
            return math.max(1, math.ceil((culture:GetCultureCost(idx) - culture:GetCulturalProgress(idx)) / rate))
        end, nil)) or -1
    end
    if t <= 0 then return "?" end
    return t
end

-- Era score against the dark and golden age lines, and how long the era has left
-- (worked out the way the game's own era panel does it).
local function eraInfo(pid, turn)
    if Game.GetEras == nil then return nil end
    local eras = Game.GetEras()
    local info = { name = loc(GameInfo.Eras[eras:GetCurrentEra()]) }
    local score = eras:GetPlayerCurrentScore(pid)
    local dark = eras:GetPlayerDarkAgeThreshold(pid)
    local golden = eras:GetPlayerGoldenAgeThreshold(pid)
    local left = nil
    local countdown = (tonumber(try(function() return eras:GetNextEraCountdown() end, nil)) or -1) + 1
    if countdown > 0 then
        left = countdown .. " 回合后进入新时代"
    else
        local lo = tonumber(try(function() return eras:GetCurrentEraMinimumEndTurn() end, nil))
        local hi = tonumber(try(function() return eras:GetCurrentEraMaximumEndTurn() end, nil))
        if lo ~= nil and hi ~= nil and hi > 0 then
            lo, hi = lo - turn, hi - turn
            local wait = tonumber(try(function() return GlobalParameters.NEXT_ERA_TURN_COUNTDOWN end, nil))
            if wait ~= nil and lo < wait then lo = wait end
            if hi < 0 then hi = 0 end
            if lo >= hi then
                left = "本时代最多还剩 " .. hi .. " 回合"
            else
                left = "本时代还剩 " .. lo .. "–" .. hi .. " 回合"
            end
        end
    end
    local line = "时代分 " .. num(score) .. "（黑暗线 " .. num(dark) .. " · 黄金线 " .. num(golden) .. "）："
    if score < dark then
        info.darkRisk = true
        info.clause = "时代分还差 " .. num(dark - score) .. " 分才能避开黑暗时代"
        line = line .. red("还差 " .. num(dark - score) .. " 分才能避开黑暗时代")
    elseif score < golden then
        info.clause = "离黄金时代还差 " .. num(golden - score) .. " 分"
        line = line .. info.clause
    else
        info.clause = "时代分已够黄金时代"
        line = line .. "已够黄金时代"
    end
    if left ~= nil then
        info.clause = info.clause .. "（" .. left .. "）"
        line = line .. "（" .. left .. "）"
    end
    info.line = line
    return info
end

local function cityLine(c, note)
    local name = tostring(Locale.Lookup(c:GetName()))
    local pop = c:GetPopulation()
    local parts = { name .. " [ICON_Citizen]" .. pop }
    local producing = nil
    pcall(function()
        local bq = c:GetBuildQueue()
        if bq:GetSize() > 0 then
            local h = bq:GetCurrentProductionTypeHash()
            if h ~= nil and h ~= 0 then
                producing = loc(productionRow(h)) .. " " .. bq:GetTurnsLeft() .. " 回合"
            end
        end
    end)
    if producing ~= nil then
        parts[#parts + 1] = "[ICON_Production]" .. producing
    else
        parts[#parts + 1] = red("[ICON_Production]没有在生产")
        note("noprod", name)
    end
    pcall(function()
        local g = c:GetGrowth()
        local surplus = g:GetFoodSurplus()
        if surplus < 0 then
            parts[#parts + 1] = red("[ICON_Food]缺粮 " .. num(surplus))
            note("starving", name, name .. "（每回合 " .. num(surplus) .. "）")
        else
            local turns = g:GetTurnsUntilGrowth()
            if turns ~= nil and turns > 0 then parts[#parts + 1] = "[ICON_Food]" .. turns .. " 回合后长人" end
        end
        local housing = g:GetHousing()
        if pop >= housing then
            parts[#parts + 1] = red("[ICON_Housing]" .. pop .. "/" .. num(housing))
            note("housing", name, name .. "（" .. pop .. "/" .. num(housing) .. "）")
        end
        local have, need = g:GetAmenities(), g:GetAmenitiesNeeded()
        if have < need then
            parts[#parts + 1] = red("[ICON_Amenities]" .. num(have) .. "/" .. num(need))
            note("amenity", name, name .. "（" .. num(have) .. "/" .. num(need) .. "）")
        end
    end)
    pcall(function()
        if c.GetCulturalIdentity == nil then return end
        local identity = c:GetCulturalIdentity()
        local perTurn = identity:GetLoyaltyPerTurn()
        if perTurn < 0 then
            parts[#parts + 1] = red("忠诚 " .. num(identity:GetLoyalty()) .. "（" .. num(perTurn) .. "/回合）")
            note("loyalty", name, name .. "（每回合 " .. num(perTurn) .. "）")
        end
    end)
    return table.concat(parts, " · ")
end

local function isBarbarian(pid)
    return try(function() return Players[pid]:IsBarbarian() end, false) == true
end

local function hostile(pid, owner)
    if owner == nil or owner == pid then return false end
    if isBarbarian(owner) then return true end
    return try(function() return Players[pid]:GetDiplomacy():IsAtWarWith(owner) end, false) == true
end

-- Enemy and barbarian units the player can see near a city.
local function threatsNear(pid, c)
    local out = {}
    local cx, cy = c:GetX(), c:GetY()
    for dy = -DIGEST_RADIUS, DIGEST_RADIUS do
        for dx = -DIGEST_RADIUS, DIGEST_RADIUS do
            local tx, ty = cx + dx, cy + dy
            local d = Map.GetPlotDistance(cx, cy, tx, ty)
            if d >= 1 and d <= DIGEST_RADIUS then
                local units = civmcpObsUnitsAt(tx, ty)
                if units ~= nil then
                    for u in units:Units() do
                        local owner = u:GetOwner()
                        if hostile(pid, owner) then
                            local who = isBarbarian(owner) and "蛮族" or civName(owner)
                            out[#out + 1] = who .. loc(GameInfo.Units[u:GetType()]) .. "（" .. d .. " 格）"
                        end
                    end
                end
            end
        end
    end
    return out
end

local function unitSummary(p)
    local counts, order, total, hurt = {}, {}, 0, 0
    for _, u in p:GetUnits():Members() do
        if u:GetX() >= 0 then
            total = total + 1
            local nm = loc(GameInfo.Units[u:GetType()])
            if counts[nm] == nil then
                counts[nm] = 0
                order[#order + 1] = nm
            end
            counts[nm] = counts[nm] + 1
            if try(function() return u:GetDamage() end, 0) > 0 then hurt = hurt + 1 end
        end
    end
    local list = {}
    for _, nm in ipairs(order) do list[#list + 1] = nm .. "×" .. counts[nm] end
    return total, hurt, list
end

-- The two lines at the top: where things stand and what to do first.
local function summarize(f)
    local s
    if #f.wars > 0 then
        s = "正和" .. table.concat(f.wars, "、") .. "交战"
        if #f.threatCities > 0 then s = s .. "，" .. joinNames(f.threatCities, 2) .. "附近有敌军" end
    elseif #f.threatCities > 0 then
        s = joinNames(f.threatCities, 2) .. "附近有敌军或蛮族"
    else
        s = "没有战事"
    end
    s = s .. "；" .. f.cityCount .. " 座城"
    if f.goldPT < 0 then s = s .. "，金币每回合 " .. num(f.goldPT) end
    if f.era ~= nil then s = s .. "，" .. f.era.clause end
    s = s .. "。"

    local picks = {}
    local function pick(t) if #picks < 2 then picks[#picks + 1] = t end end
    local g = f.groups
    if #f.threatCities > 0 then pick("守住" .. joinNames(f.threatCities, 2)) end
    if #f.blockMain > 0 then pick(table.concat(f.blockMain, "、")) end
    if #g.noprod > 0 and not f.productionBlocked then pick("给" .. joinNames(g.noprod, 3) .. "选生产") end
    if #g.starving > 0 then pick("调整" .. joinNames(g.starving, 2) .. "的工作地块，别再缺粮") end
    if #g.loyalty > 0 then pick("稳住" .. joinNames(g.loyalty, 2) .. "的忠诚度") end
    if f.goldPT < 0 then pick("把每回合的金币收入扭正") end
    if f.era ~= nil and f.era.darkRisk then pick("多拿时代分，避开黑暗时代") end
    if f.faith >= RICH_FAITH then pick("花掉攒下的 " .. num(f.faith) .. " 信仰") end
    if f.gold >= RICH_GOLD then pick("花掉攒下的 " .. num(f.gold) .. " 金币") end
    if #g.amenity > 0 then pick("解决" .. joinNames(g.amenity, 2) .. "的宜居度") end
    if #g.housing > 0 then pick("给" .. joinNames(g.housing, 2) .. "加住房") end
    if f.governors > 0 then pick("用掉 " .. f.governors .. " 个总督头衔") end
    if f.envoys > 0 then pick("派出 " .. f.envoys .. " 个使者") end
    if f.hurt > 0 and (#f.wars > 0 or #f.threatCities > 0) then pick("让受伤的单位先回血") end
    if #f.blockUnits > 0 then pick(table.concat(f.blockUnits, "、")) end
    local advice
    if #picks == 0 then
        advice = "没有急事，按计划发展；可以想想下一个区域或奇观。"
    elseif #picks == 1 then
        advice = picks[1] .. "。"
    else
        advice = "先" .. picks[1] .. "，再" .. picks[2] .. "。"
    end
    return s, advice
end

-- The panel's text (a list of lines) and its title.
local function digest()
    local pid = me()
    local p = Players[pid]
    if p == nil then return { "现在没有可以查看的玩家（观战或自动游戏中）。" }, "局势速览" end
    local turn = curTurn()
    local groups, details, extra = {}, {}, {}
    for _, k in ipairs(NOTE_KINDS) do
        groups[k[1]] = {}
        details[k[1]] = {}
    end
    local function note(kind, name, detail)
        groups[kind][#groups[kind] + 1] = name
        details[kind][#details[kind] + 1] = detail or name
    end
    local f = { groups = groups, wars = {}, threatCities = {}, cityCount = 0, governors = 0, envoys = 0, hurt = 0 }

    f.goldPT = tonumber(try(function()
        local t = p:GetTreasury()
        return t:GetGoldYield() - t:GetTotalMaintenance()
    end, 0)) or 0
    f.gold = tonumber(try(function() return p:GetTreasury():GetGoldBalance() end, 0)) or 0
    f.faith = tonumber(try(function() return p:GetReligion():GetFaithBalance() end, 0)) or 0
    local yields = "[ICON_Science]" .. num(try(function() return p:GetTechs():GetScienceYield() end, 0))
        .. "  [ICON_Culture]" .. num(try(function() return p:GetCulture():GetCultureYield() end, 0))
        .. "  [ICON_Gold]" .. num(f.gold)
        .. "（" .. (f.goldPT < 0 and red(signed(f.goldPT)) or signed(f.goldPT)) .. "）"
        .. "  [ICON_Faith]" .. num(f.faith)
        .. "（" .. signed(try(function() return p:GetReligion():GetFaithYield() end, 0)) .. "）"
    local favor = try(function() return p:GetFavor() end, nil) -- Gathering Storm only
    if favor ~= nil then yields = yields .. "  [ICON_Favor]" .. num(favor) end
    if f.goldPT < 0 then extra[#extra + 1] = "金币每回合 " .. num(f.goldPT) .. "，存款会越来越少" end

    local research, civic = red("研究：还没选"), red("市政：还没选")
    pcall(function()
        local techs = p:GetTechs()
        local idx = techs:GetResearchingTech()
        if idx ~= nil and idx >= 0 then
            research = "研究：" .. loc(GameInfo.Technologies[idx]) .. "（" .. try(function() return techs:GetTurnsToResearch(idx) end, "?") .. " 回合）"
        end
    end)
    pcall(function()
        local culture = p:GetCulture()
        local idx = culture:GetProgressingCivic()
        if idx ~= nil and idx >= 0 then
            civic = "市政：" .. loc(GameInfo.Civics[idx]) .. "（" .. civicTurns(culture, idx) .. " 回合）"
        end
    end)

    local era = nil
    pcall(function() era = eraInfo(pid, turn) end)
    f.era = era

    local blockLines, blockTypes = blockers(pid)
    f.blockMain, f.blockUnits = blockActions(blockTypes)
    f.productionBlocked = blocking(blockTypes, "ENDTURN_BLOCKING_PRODUCTION")

    local cityLines, threats = {}, {}
    pcall(function()
        for _, c in p:GetCities():Members() do
            f.cityCount = f.cityCount + 1
            local ok, text = pcall(cityLine, c, note)
            if ok then cityLines[#cityLines + 1] = text end
            local okNear, near = pcall(threatsNear, pid, c)
            if okNear and #near > 0 then
                local name = tostring(Locale.Lookup(c:GetName()))
                f.threatCities[#f.threatCities + 1] = name
                threats[#threats + 1] = red(name .. "附近：" .. table.concat(near, "、"))
            end
        end
    end)

    pcall(function()
        if p.GetGovernors == nil then return end
        local governors = p:GetGovernors()
        local free = governors:GetGovernorPoints() - governors:GetGovernorPointsSpent()
        if free > 0 and not blocking(blockTypes, "ENDTURN_BLOCKING_GOVERNOR_APPOINTMENT", "ENDTURN_BLOCKING_GOVERNOR_PROMOTION") then
            f.governors = free
            extra[#extra + 1] = "有 " .. free .. " 个总督头衔还没用"
        end
    end)
    pcall(function()
        local tokens = p:GetInfluence():GetTokensToGive()
        if tokens > 0 and not blocking(blockTypes, "ENDTURN_BLOCKING_GIVE_INFLUENCE_TOKEN") then
            f.envoys = tokens
            extra[#extra + 1] = "有 " .. tokens .. " 个使者可以派"
        end
    end)

    pcall(function()
        local diplomacy = p:GetDiplomacy()
        for _, other in ipairs(PlayerManager.GetAliveMajors()) do
            local i = other:GetID()
            if i ~= pid and diplomacy:HasMet(i) and diplomacy:IsAtWarWith(i) then
                f.wars[#f.wars + 1] = civName(i)
            end
        end
    end)

    local unitLine = nil
    pcall(function()
        local total, hurt, list = unitSummary(p)
        f.hurt = hurt
        unitLine = "单位 " .. total .. " 个"
        if #list > 0 then unitLine = unitLine .. "：" .. table.concat(list, "、") end
        if hurt > 0 then unitLine = unitLine .. " · 受伤 " .. hurt .. " 个" end
    end)

    local out = {}
    local function add(s) out[#out + 1] = s end
    local okSum, situation, advice = pcall(summarize, f)
    if okSum then
        add(tag("局势：") .. situation)
        add(tag("建议：") .. advice)
        add("")
    end
    add(yields)
    add(research .. "    " .. civic)
    if era ~= nil then add(era.line) end

    add("")
    add(head("结束回合前要做"))
    if #blockLines == 0 then
        add("[ICON_CheckSuccess]没有挡着结束回合的事")
    else
        for _, s in ipairs(blockLines) do add("[ICON_Bullet]" .. s) end
    end
    local notes = {}
    for _, k in ipairs(NOTE_KINDS) do
        local list = details[k[1]]
        if #list > 0 then notes[#notes + 1] = "[ICON_Bullet]" .. k[2] .. "：" .. table.concat(list, "、") end
    end
    for _, s in ipairs(extra) do notes[#notes + 1] = "[ICON_Bullet]" .. s end
    if #notes > 0 then
        add("")
        add(head("值得注意"))
        for _, s in ipairs(notes) do add(s) end
    end
    add("")
    add(head("城市 " .. f.cityCount .. " 座"))
    for _, s in ipairs(cityLines) do add(s) end
    add("")
    add(head("军情"))
    if #f.wars > 0 then add(red("交战中：" .. table.concat(f.wars, "、"))) end
    for _, s in ipairs(threats) do add(s) end
    if #f.wars == 0 and #threats == 0 then add("没有交战，城市附近看不到敌军") end
    if unitLine ~= nil then add(unitLine) end

    local title = "局势速览 · 第 " .. turn .. " 回合"
    if era ~= nil then title = title .. " · " .. era.name end
    return out, title
end

local function refreshPanel()
    g_panelDirty = false
    g_panelAt = g_clock
    local ok, lines, title = pcall(digest)
    if not ok then
        lines = { red("读取局势出错：" .. tostring(lines)) }
        title = "局势速览"
    end
    uiText(Controls.DigestTitle, title)
    uiText(Controls.DigestBody, table.concat(lines, "[NEWLINE]"))
    pcall(function() Controls.DigestScroll:CalculateInternalSize() end)
end

local function openPanel()
    g_panelOpen = true
    uiHide(Controls.DigestPanel, false)
    refreshPanel()
end

local function closePanel()
    g_panelOpen = false
    uiHide(Controls.DigestPanel, true)
end

local function togglePanel()
    if g_panelOpen then closePanel() else openPanel() end
end

local function askMentor()
    if g_askAt ~= nil and g_clock - g_askAt < ASK_GAP then
        uiText(Controls.DigestStatus, "刚请过导师，稍等回答。")
        return
    end
    g_askAt = g_clock
    event("analyze_request", { turn = curTurn() })
    wantAll("analyze")
    uiText(Controls.DigestStatus, "已请导师分析第 " .. curTurn() .. " 回合：回答会用语音说出来，也会显示在导师字幕里（导师要在这台电脑上运行）。")
end

-- The game cannot hear back from the mentor, so the mentor confirms by voice.
local function askDepth(d)
    if g_depthAsked == d.level and g_depthAt ~= nil and g_clock - g_depthAt < DEPTH_GAP then return end
    g_depthAsked = d.level
    g_depthAt = g_clock
    event("depth", { level = d.level })
    uiText(Controls.DigestStatus, "已请导师把思考深度调成“" .. d.label .. "”，导师会用语音确认（导师要在这台电脑上运行）。")
end

local function panelTick()
    if g_panelOpen and g_panelDirty and g_clock - g_panelAt >= 0.5 then refreshPanel() end
end

local function markDirty() g_panelDirty = true end

-- Make room on the launch bar the way the launch bar does it itself.
local function resizeLaunchBar(stack)
    stack:CalculateSize()
    local width = stack:GetSizeX()
    uiWidth(ContextPtr:LookUpControl("/InGame/LaunchBar/LaunchBacking"), width + 116)
    uiWidth(ContextPtr:LookUpControl("/InGame/LaunchBar/LaunchBackingTile"), width - 20)
    uiWidth(ContextPtr:LookUpControl("/InGame/LaunchBar/LaunchBarDropShadow"), width)
    LuaEvents.LaunchBar_Resize(width)
end

local function attachLaunchButton()
    if g_launch ~= nil then return end
    local stack = ContextPtr:LookUpControl("/InGame/LaunchBar/ButtonStack")
    if stack == nil then return end
    local item = {}
    ContextPtr:BuildInstanceForControl("LaunchBarItem", item, stack)
    if item.LaunchItemButton == nil then return end
    item.LaunchItemButton:RegisterCallback(Mouse.eLClick, function() pcall(togglePanel) end)
    ContextPtr:BuildInstanceForControl("LaunchBarPinInstance", {}, stack)
    g_launch = item
    pcall(resizeLaunchBar, stack)
end

local function onInput(input)
    if not g_panelOpen then return false end
    local ok, handled = pcall(function()
        if input:GetMessageType() == KeyEvents.KeyUp and input:GetKey() == Keys.VK_ESCAPE then
            closePanel()
            return true
        end
        return false
    end)
    return ok and handled == true
end

local function panelInit()
    pcall(function()
        Controls.DigestClose:RegisterCallback(Mouse.eLClick, function() pcall(closePanel) end)
        Controls.DigestRefresh:RegisterCallback(Mouse.eLClick, function() pcall(refreshPanel) end)
        Controls.DigestAsk:RegisterCallback(Mouse.eLClick, function() pcall(askMentor) end)
    end)
    for _, d in ipairs(DEPTH_BUTTONS) do
        pcall(function()
            Controls[d.id]:RegisterCallback(Mouse.eLClick, function() pcall(askDepth, d) end)
        end)
        uiText(Controls[d.id], d.label)
    end
    -- The XML names the buttons too; setting the text here as well keeps them
    -- labelled whatever the style does with its String.
    uiText(Controls.DigestRefresh, "刷新")
    uiText(Controls.DigestAsk, "请导师分析本回合")
    uiText(Controls.DigestStatus, STATUS_DEFAULT)
    pcall(function() ContextPtr:SetInputHandler(onInput, true) end)
    g_panelTick = panelTick
    on("LoadGameViewStateDone", attachLaunchButton)
    on("LocalPlayerTurnBegin", function()
        uiText(Controls.DigestStatus, STATUS_DEFAULT)
        markDirty()
    end)
    for _, name in ipairs({ "CityProductionChanged", "CityProductionCompleted", "CityPopulationChanged",
        "ResearchChanged", "CivicChanged", "TreasuryChanged", "UnitMoveComplete", "UnitAddedToMap",
        "UnitRemovedFromMap", "UnitDamageChanged", "NotificationAdded", "NotificationDismissed",
        "DiplomacyDeclareWar", "DiplomacyMakePeace" }) do
        on(name, markDirty)
    end
end
"""


def _query_function(spec: QuerySpec) -> str:
    body = sanitize(spec.builder())
    indented = "\n".join(
        ("    " + line) if line.strip() else ""
        for line in body.strip("\n").splitlines()
    )
    return (
        f"-- query: {spec.name} (from civ_mcp.lua.{spec.builder.__name__})\n"
        f"local function q_{spec.name}(print)\n{indented}\nend\n"
        f'QUERIES["{spec.name}"] = {{ fn = q_{spec.name}, minGap = {spec.min_gap_s}, refresh = {spec.refresh_s} }}\n'
        f'ORDER[#ORDER + 1] = "{spec.name}"\n'
    )


def _trigger_lines(catalog: tuple[QuerySpec, ...]) -> str:
    by_event: dict[tuple[str, str], list[str]] = {}
    for spec in catalog:
        for event_name, scope in spec.triggers:
            by_event.setdefault((event_name, scope), []).append(spec.name)
    lines = []
    for (event_name, scope), names in by_event.items():
        wants = " ".join(f'want("{n}", "{event_name}")' for n in names)
        if scope == "me":
            lines.append(
                f'    on("{event_name}", function(pid) if isMe(pid) then {wants} end end)'
            )
        else:
            lines.append(f'    on("{event_name}", function() {wants} end)')
    return "\n".join(lines)


def _runtime_tail(catalog: tuple[QuerySpec, ...]) -> str:
    return _RUNTIME_TAIL.replace("@@TRIGGERS@@", _trigger_lines(catalog)).replace(
        "@@PANEL@@", _PANEL_LUA
    )


def generate_lua(catalog: tuple[QuerySpec, ...] = CATALOG) -> str:
    parts = [_RUNTIME_HEAD]
    for spec in catalog:
        parts.append("\n" + _query_function(spec))
    parts.append(_runtime_tail(catalog))
    return "".join(parts)


# The panel and the launch-bar button. Layout and styles follow the game's
# own MapPinListPanel and LaunchBar; the instances are built by the Lua. The
# buttons use the game's text button styles (MainButton, ButtonLightWeight,
# ButtonLightweightSmall): ButtonControl, used before, showed no text.
_CONTEXT_XML = """\
<?xml version="1.0" encoding="utf-8"?>
<Context Name="@@CONTEXT@@">
  <Grid ID="DigestPanel" Anchor="L,T" Offset="8,100" Size="540,640" Texture="Tracker_OptionsBacking" SliceCorner="55,61" SliceSize="1,1" SliceTextureSize="121,119" ConsumeAllMouse="1" Hidden="1">
    <Label ID="DigestTitle" Anchor="L,T" Offset="28,18" Style="FontFlair16" FontStyle="Glow" Color0="106,93,69,255" Color1="0,0,0,150" Color2="146,133,109,255" String="局势速览"/>
    <Button ID="DigestClose" Anchor="R,T" Offset="12,10" Style="CloseButtonSmall" ToolTip="关闭（Esc）"/>
    <ScrollPanel ID="DigestScroll" Anchor="L,T" Offset="28,48" Size="476,442" Vertical="1">
      <Label ID="DigestBody" Anchor="L,T" WrapWidth="464" Style="FontNormal14" FontStyle="Shadow" Color0="208,212,217,255" Color1="0,0,0,150" String=""/>
      <ScrollBar Anchor="R,C" AnchorSide="O,I" Offset="6,0" Style="ScrollVerticalBar" Color="21,18,12,255">
        <Thumb Color="106,93,69,255"/>
      </ScrollBar>
    </ScrollPanel>
    <Label ID="DepthLabel" Anchor="L,B" Offset="28,114" Style="FontNormal14" FontStyle="Shadow" Color0="208,212,217,255" Color1="0,0,0,150" String="导师思考深度："/>
    <GridButton ID="DepthFast" Anchor="L,B" Offset="140,108" Size="64,28" Style="ButtonLightweightSmall" String="快" ToolTip="深度问题也不再长时间思考，几秒内回答"/>
    <GridButton ID="DepthNormal" Anchor="L,B" Offset="210,108" Size="64,28" Style="ButtonLightweightSmall" String="中" ToolTip="深度问题稍微想一下再回答（默认）"/>
    <GridButton ID="DepthDeep" Anchor="L,B" Offset="280,108" Size="64,28" Style="ButtonLightweightSmall" String="深" ToolTip="深度问题会想得很久，适合回合间隙"/>
    <Label ID="DepthHint" Anchor="L,B" Offset="356,114" Style="FontNormal12" FontStyle="Shadow" Color0="170,170,170,255" Color1="0,0,0,150" String="也能说“深度调快”"/>
    <GridButton ID="DigestRefresh" Anchor="L,B" Offset="28,56" Size="130,41" Style="ButtonLightWeight" String="刷新" ToolTip="重新读一遍本回合的数据"/>
    <GridButton ID="DigestAsk" Anchor="R,B" Offset="36,56" Size="300,41" Style="MainButton" String="请导师分析本回合" ToolTip="让这台电脑上运行的文明6语音导师分析这回合：回答用语音说出来，也显示在导师字幕里"/>
    <Label ID="DigestStatus" Anchor="L,B" Offset="28,16" WrapWidth="476" Style="FontNormal12" FontStyle="Shadow" Color0="170,170,170,255" Color1="0,0,0,150" String="只显示你自己看得到的信息。"/>
  </Grid>
  <Instance Name="LaunchBarItem">
    <Button ID="LaunchItemButton" Anchor="L,C" Size="49,49" Texture="LaunchBar_Hook_GovernmentButton" Style="ButtonNormalText" StateOffsetIncrement="0,49" ToolTip="局势速览：这回合要处理的事一眼看完（文明6语音导师）">
      <Image ID="LaunchItemIcon" Anchor="C,C" Size="32,32" IconSize="32" Icon="ADVISOR_GENERIC"/>
    </Button>
  </Instance>
  <Instance Name="LaunchBarPinInstance">
    <Image ID="Pin" Anchor="L,C" Offset="0,-2" Size="7,7" Texture="LaunchBar_TrackPip" Color="255,255,255,200"/>
  </Instance>
</Context>
"""


def generate_xml() -> str:
    return _CONTEXT_XML.replace("@@CONTEXT@@", CONTEXT)


def generate_modinfo() -> str:
    return f"""<?xml version="1.0" encoding="utf-8"?>
<Mod id="{MOD_ID}" version="2">
  <Properties>
    <Name>{MOD_NAME}</Name>
    <Description>Read-only UI helper for civ-mentor. Adds a launch-bar button that opens a turn digest of what the local player can see, and prints the same player-visible data (own empire, met civs, visible units) to Lua.log for a coach running on the same PC. No gameplay changes, no network messages, nothing stored in the save.</Description>
    <Teaser>Read-only UI telemetry for civ-mentor (AffectsSavedGames=0)</Teaser>
    <Authors>civ6-mcp</Authors>
    <AffectsSavedGames>0</AffectsSavedGames>
    <SupportsSinglePlayer>1</SupportsSinglePlayer>
    <SupportsMultiplayer>1</SupportsMultiplayer>
    <SupportsHotSeat>0</SupportsHotSeat>
    <CompatibleVersions>1.2,2.0</CompatibleVersions>
  </Properties>
  <InGameActions>
    <AddUserInterfaces id="{CONTEXT}UI">
      <Properties>
        <Context>InGame</Context>
      </Properties>
      <File>{CONTEXT}.xml</File>
    </AddUserInterfaces>
  </InGameActions>
  <Files>
    <File>{CONTEXT}.xml</File>
    <File>{CONTEXT}.lua</File>
  </Files>
</Mod>
"""


@dataclass
class BuildReport:
    out_dir: Path
    files: dict[str, str] = field(default_factory=dict)  # name -> sha256
    queries: list[str] = field(default_factory=list)
    issues: list[LintIssue] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.issues

    @property
    def fingerprint(self) -> str:
        return _fingerprint(self.files)


def lint_mod_sources(catalog: tuple[QuerySpec, ...] = CATALOG) -> list[LintIssue]:
    issues: list[LintIssue] = []
    for spec in catalog:
        issues += lint_read_only(sanitize(spec.builder()), where=f"query:{spec.name}")
    runtime = _RUNTIME_HEAD + _runtime_tail(catalog)
    issues += lint_read_only(runtime, where="runtime", allow=RUNTIME_ALLOW)
    return issues


def render_files(catalog: tuple[QuerySpec, ...] = CATALOG) -> dict[str, str]:
    return {
        f"{CONTEXT}.lua": generate_lua(catalog),
        f"{CONTEXT}.xml": generate_xml(),
        MODINFO_NAME: generate_modinfo(),
    }


def build_mod(out_dir: Path, catalog: tuple[QuerySpec, ...] = CATALOG) -> BuildReport:
    """Write the mod into ``out_dir`` if, and only if, the lint passes."""
    report = BuildReport(out_dir=Path(out_dir), queries=[s.name for s in catalog])
    report.issues = lint_mod_sources(catalog)
    files = render_files(catalog)
    for name, text in files.items():
        report.files[name] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if not report.ok:
        return report
    report.out_dir.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        # Civ 6 reads these as UTF-8; LF line endings keep builds byte-identical.
        (report.out_dir / name).write_bytes(text.encode("utf-8"))
    return report


def _fingerprint(file_hashes: dict[str, str]) -> str:
    h = hashlib.sha256()
    for name in sorted(file_hashes):
        h.update(f"{name}:{file_hashes[name]}\n".encode())
    return h.hexdigest()[:16]


def expected_fingerprint() -> str:
    """Fingerprint a fresh build would have; every player should see the same one."""
    return _fingerprint(
        {
            n: hashlib.sha256(t.encode("utf-8")).hexdigest()
            for n, t in render_files().items()
        }
    )


def installed_fingerprint(mod_dir: Path) -> str | None:
    """Fingerprint of mod files on disk, or None when any is missing."""
    hashes: dict[str, str] = {}
    for name in render_files():
        path = Path(mod_dir) / name
        if not path.exists():
            return None
        hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return _fingerprint(hashes)


def install_mod(build_dir: Path, mods_dir: Path) -> Path:
    """Copy a built mod folder into Civ 6's Mods folder (replacing our own copy only)."""
    src = Path(build_dir)
    if not (src / MODINFO_NAME).exists():
        raise FileNotFoundError(
            f"{src} does not contain {MODINFO_NAME}; run `civ-mentor mod build` first"
        )
    dest = Path(mods_dir) / MOD_FOLDER
    if dest.exists():
        if not (dest / MODINFO_NAME).exists():
            raise FileExistsError(f"{dest} exists but is not this mod; not touching it")
        shutil.rmtree(dest)
    shutil.copytree(src, dest)
    return dest


def install_fresh(mods_dir: Path) -> Path:
    """Generate the mod (lint first) and install it in one step; nothing is written if the lint fails."""
    import tempfile

    with tempfile.TemporaryDirectory(prefix="civ6-mentor-mod-") as tmp:
        report = build_mod(Path(tmp) / MOD_FOLDER)
        if not report.ok:
            raise ValueError(
                "只读检查没通过：" + "; ".join(str(i) for i in report.issues)
            )
        Path(mods_dir).mkdir(parents=True, exist_ok=True)
        return install_mod(report.out_dir, mods_dir)


def uninstall_mod(mods_dir: Path) -> bool:
    """Remove our mod folder; False when it was not installed. Never touches other folders."""
    dest = Path(mods_dir) / MOD_FOLDER
    if not dest.exists():
        return False
    if not (dest / MODINFO_NAME).exists():
        raise FileExistsError(f"{dest} exists but is not this mod; not touching it")
    shutil.rmtree(dest)
    return True


# ---------------------------------------------------------------------------
# One-click package for friends (no Python needed on their side)
# ---------------------------------------------------------------------------

_PACKAGE_BAT = """\
@echo off
chcp 65001 >nul
if not exist "%~dp0install.ps1" (
  echo 请先把整个压缩包解压到一个文件夹，再双击运行。
  echo Please extract the whole zip first, then run this file again.
  pause
  exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" -Action @@ACTION@@
pause
"""

_PACKAGE_PS1 = """\
param(
    [ValidateSet("install", "uninstall")][string]$Action = "install",
    [string]$ModsDir = ""
)
$ErrorActionPreference = "Stop"
$ModFolder = "@@FOLDER@@"
$ModInfo = "@@MODINFO@@"
$Fingerprint = "@@FINGERPRINT@@"
$Files = [ordered]@{
@@MANIFEST@@
}

function Get-DocumentsDir {
    try {
        $p = (Get-ItemProperty "HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Explorer\\User Shell Folders" -ErrorAction Stop).Personal
        if ($p) {
            $p = [Environment]::ExpandEnvironmentVariables($p)
            if (Test-Path -LiteralPath $p) { return $p }
        }
    } catch {}
    return [Environment]::GetFolderPath("MyDocuments")
}

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$src = Join-Path $here $ModFolder
if ($ModsDir) { $mods = $ModsDir } else { $mods = Join-Path (Get-DocumentsDir) "My Games\\Sid Meier's Civilization VI\\Mods" }
$dest = Join-Path $mods $ModFolder

Write-Host ""
Write-Host "文明6 语音导师 · 只读观察 Mod（指纹 $Fingerprint）" -ForegroundColor Cyan
Write-Host ""

if ($Action -eq "uninstall") {
    if (-not (Test-Path -LiteralPath $dest)) { Write-Host "没有安装过，不需要卸载。"; exit 0 }
    if (-not (Test-Path -LiteralPath (Join-Path $dest $ModInfo))) {
        Write-Host "$dest 不是这个 Mod，没有做任何改动。" -ForegroundColor Yellow
        exit 1
    }
    Remove-Item -LiteralPath $dest -Recurse -Force
    Write-Host "已卸载：$dest" -ForegroundColor Green
    exit 0
}

foreach ($name in $Files.Keys) {
    $file = Join-Path $src $name
    if (-not (Test-Path -LiteralPath $file)) {
        Write-Host "安装包不完整：缺少 $name。请重新解压整个压缩包。" -ForegroundColor Red
        exit 1
    }
    $hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $file).Hash.ToLower()
    if ($hash -ne $Files[$name]) {
        Write-Host "文件校验失败：$name（安装包可能损坏或被改动），没有安装。" -ForegroundColor Red
        exit 1
    }
}

if (Test-Path -LiteralPath $dest) {
    if (-not (Test-Path -LiteralPath (Join-Path $dest $ModInfo))) {
        Write-Host "$dest 已存在但不是这个 Mod，没有做任何改动。" -ForegroundColor Yellow
        exit 1
    }
    Remove-Item -LiteralPath $dest -Recurse -Force
}
New-Item -ItemType Directory -Force -Path $mods | Out-Null
Copy-Item -LiteralPath $src -Destination $dest -Recurse
Write-Host "已安装到：$dest" -ForegroundColor Green
Write-Host "指纹：$Fingerprint（和房主、其他朋友核对，必须一致）"
Write-Host ""
Write-Host "房主：创建联机游戏时，在「附加内容」里勾选启用「@@MODNAME@@」。"
Write-Host "其他人：装好即可。游戏开着的话，重启游戏后生效。"
"""
# PowerShell treats the curly quotes “ ” ‘ ’ as string delimiters, so the script must not contain them.

_PACKAGE_README = """\
文明6 语音导师 · 只读观察 Mod
指纹：@@FINGERPRINT@@

【这是什么】
一个只读的界面 Mod：把你自己界面上能看到的信息（自己的城市、单位、科技等，
以及看得见的格子上的单位）写进游戏日志 Lua.log，给本机的“文明6 语音导师”读取。
它不改任何游戏规则，不发任何网络消息，不写进存档（AffectsSavedGames=0），
也不读取别人看不到的信息（比如对手的金币和军力）。

【安装】双击 Install-Mod.bat
【卸载】双击 Uninstall-Mod.bat
（先把整个压缩包解压，不要在压缩包里直接双击。）

【局势速览】
游戏左上角的按钮栏（科技、市政、政体旁边）多了一个顾问头像按钮。
点它打开“局势速览”：最上面一句局势、一句短期建议（按固定规则算的），
下面是结束回合前要做的事、值得注意的问题、每座城在造什么、
城市附近看得见的敌军。只显示你自己看得到的信息；按 Esc 或右上角的叉关闭。
面板里的“请导师分析本回合”和“导师思考深度 快/中/深”需要这台电脑上开着语音导师：
回答和确认都用语音说出来，也显示在导师字幕里。没开导师时点了不会有人回答，面板照常可用。
（面板文字是中文，游戏语言要设成中文才显示正常。）

【联机】
房主和所有玩家都装同一份（安装时显示的指纹要一致）。
房主创建游戏时在“附加内容”里勾选启用它；其他人装好即可。
没有装语音导师的朋友也能用局势速览面板；除此之外没有任何影响，只是游戏日志里多几行文字。
"""


def _bom_text(text: str) -> bytes:
    """UTF-8 with BOM and CRLF: what Windows PowerShell 5.1 and Notepad read correctly."""
    return b"\xef\xbb\xbf" + text.replace("\r\n", "\n").replace("\n", "\r\n").encode(
        "utf-8"
    )


def package_files() -> tuple[dict[str, bytes], str]:
    """Every file of the friends' package (path inside the zip -> bytes) and the mod fingerprint."""
    issues = lint_mod_sources()
    if issues:
        raise ValueError("只读检查没通过：" + "; ".join(str(i) for i in issues))
    rendered = {name: text.encode("utf-8") for name, text in render_files().items()}
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in rendered.items()}
    fingerprint = _fingerprint(hashes)
    manifest = "\n".join(f'    "{name}" = "{hashes[name]}"' for name in sorted(hashes))
    ps1 = (
        _PACKAGE_PS1.replace("@@FOLDER@@", MOD_FOLDER)
        .replace("@@MODINFO@@", MODINFO_NAME)
        .replace("@@MODNAME@@", MOD_NAME)
        .replace("@@FINGERPRINT@@", fingerprint)
        .replace("@@MANIFEST@@", manifest)
    )
    if any(q in ps1 for q in "“”‘’„"):
        raise ValueError(
            "install.ps1 must not contain curly quotes (PowerShell reads them as string delimiters)"
        )
    files: dict[str, bytes] = {
        f"{MOD_FOLDER}/{name}": data for name, data in rendered.items()
    }
    files["install.ps1"] = _bom_text(ps1)
    files["Install-Mod.bat"] = (
        _PACKAGE_BAT.replace("@@ACTION@@", "install")
        .replace("\n", "\r\n")
        .encode("utf-8")
    )
    files["Uninstall-Mod.bat"] = (
        _PACKAGE_BAT.replace("@@ACTION@@", "uninstall")
        .replace("\n", "\r\n")
        .encode("utf-8")
    )
    files["README.txt"] = _bom_text(
        _PACKAGE_README.replace("@@FINGERPRINT@@", fingerprint)
    )
    return files, fingerprint


def export_package(out_dir: Path) -> tuple[Path, str]:
    """Write the friends' zip into ``out_dir``; returns (zip path, fingerprint).

    Entry names are ASCII so every unzip tool, Windows Explorer included,
    extracts them correctly; timestamps are fixed so the same mod always
    gives the same zip.
    """
    import zipfile

    files, fingerprint = package_files()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / f"文明6导师-观察Mod-{fingerprint}.zip"
    tmp = zip_path.with_name(zip_path.name + ".tmp")
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        root = f"civ6-mentor-mod-{fingerprint}"
        for name in sorted(files):
            info = zipfile.ZipInfo(f"{root}/{name}", date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, files[name])
    tmp.replace(zip_path)
    return zip_path, fingerprint
