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

# The runtime may call exactly these otherwise-denied things.
RUNTIME_ALLOW = (
    "ContextPtr:SetHide(false)",
    "ContextPtr:SetUpdate(OnUpdate)",
    "local ev = Events[evName]",
    "ev.Add(",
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
    end
end

local function on(evName, fn)
    local ev = Events[evName]
    local kind = type(ev)
    if kind ~= "table" and kind ~= "userdata" then return end
    if ev.Add == nil then return end
    ev.Add(function(...) pcall(fn, ...) end)
end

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
        end
        g_seenUpdates = g_updates
    end)
@@TRIGGERS@@
    pcall(players)
    pcall(heartbeat, "init")
    wantAll("init")
end

Initialize()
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


def generate_lua(catalog: tuple[QuerySpec, ...] = CATALOG) -> str:
    parts = [_RUNTIME_HEAD]
    for spec in catalog:
        parts.append("\n" + _query_function(spec))
    parts.append(_RUNTIME_TAIL.replace("@@TRIGGERS@@", _trigger_lines(catalog)))
    return "".join(parts)


def generate_xml() -> str:
    return f'<?xml version="1.0" encoding="utf-8"?>\n<Context Name="{CONTEXT}">\n</Context>\n'


def generate_modinfo() -> str:
    return f"""<?xml version="1.0" encoding="utf-8"?>
<Mod id="{MOD_ID}" version="2">
  <Properties>
    <Name>{MOD_NAME}</Name>
    <Description>Read-only UI helper for civ-mentor. Prints what the local player can see (own empire, met civs, visible units) to Lua.log for a coach running on the same PC. No gameplay changes, no network messages, nothing stored in the save.</Description>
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
    runtime = _RUNTIME_HEAD + _RUNTIME_TAIL.replace(
        "@@TRIGGERS@@", _trigger_lines(catalog)
    )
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

【联机】
房主和所有玩家都装同一份（安装时显示的指纹要一致）。
房主创建游戏时在“附加内容”里勾选启用它；其他人装好即可。
没有装语音导师的朋友装了也没有任何影响，只是游戏日志里多几行文字。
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
