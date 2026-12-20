"""Voice mentor: observer protocol, generated mod, game store and briefing."""

from __future__ import annotations

import asyncio
import json
import re
import time
import xml.etree.ElementTree as ET

import pytest

from civ_mcp import lua as lq
from civ_mcp.mentor.game import observer_mod as om
from civ_mcp.mentor.game.briefing import BriefingBuilder, fit_blocks
from civ_mcp.mentor.game.observer_proto import (
    MARKER,
    FocusUpdate,
    Heartbeat,
    LegacySnapshot,
    ObserverDecoder,
    ObserverEvent,
    QueryResult,
    encode_frames,
    escape,
    parse_kv,
    unescape,
)
from civ_mcp.mentor.game.store import GameStore

PREFIX = "Civ6McpObserverV2: "


def _query_lines(
    seq: int, name: str, run: int, lines: list[str], *, turn: int = 42, chunk: int = 800
) -> tuple[list[str], int]:
    out = [f"{PREFIX}{MARKER}2|{seq}|qb|{name}|{run}|1/1|turn={turn};reason=test"]
    seq += 1
    for line in lines:
        frames = encode_frames(seq, "ql", name, run, line, chunk_bytes=chunk)
        out += [PREFIX + f for f in frames]
        seq += len(frames)
    out.append(f"{PREFIX}{MARKER}2|{seq}|qe|{name}|{run}|1/1|n={len(lines)}")
    return out, seq + 1


# ---------------------------------------------------------------------------
# Protocol
# ---------------------------------------------------------------------------


def test_escape_round_trip_covers_reserved_characters():
    text = "a|b~c%d\ne\rf~p~~"
    assert (
        "|" not in escape(text) and "%" not in escape(text) and "\n" not in escape(text)
    )
    assert unescape(escape(text)) == text
    assert unescape("~x~") == "~x~"  # unknown escapes pass through


def test_parse_kv_converts_numbers_and_keeps_text():
    assert parse_kv("turn=12;why=timer;waiting=1,3;ratio=0.5") == {
        "turn": 12,
        "why": "timer",
        "waiting": "1,3",
        "ratio": 0.5,
    }


def test_multi_part_utf8_line_is_reassembled():
    long_line = "CITY|罗马|" + "文明六" * 400 + "|end"
    lines, _ = _query_lines(1, "cities", 7, [long_line, "DIST|A|B|3"], chunk=100)
    assert sum("|ql|" in line for line in lines) > 3
    items = ObserverDecoder().feed_many(lines)
    assert len(items) == 1
    res = items[0]
    assert isinstance(res, QueryResult)
    assert res.lines == [long_line, "DIST|A|B|3"]
    assert res.complete and res.turn == 42 and res.reason == "test"


def test_sequence_gap_marks_result_incomplete():
    lines, _ = _query_lines(1, "units", 1, ["U1", "U2", "U3"])
    del lines[2]  # lose one frame in the middle
    dec = ObserverDecoder()
    (res,) = dec.feed_many(lines)
    assert not res.complete
    assert dec.dropped == 1


def test_count_mismatch_marks_result_incomplete():
    lines, _ = _query_lines(1, "units", 1, ["U1", "U2"])
    lines[-1] = lines[-1].replace("n=2", "n=3")
    (res,) = ObserverDecoder().feed_many(lines)
    assert not res.complete


def test_restart_clears_open_runs():
    first, _ = _query_lines(10, "overview", 3, ["A"])
    dec = ObserverDecoder()
    dec.feed_many(first[:2])  # begin + one line, then the mod reloads
    second, _ = _query_lines(1, "overview", 1, ["B"])
    items = dec.feed_many(second)
    assert dec.restarts == 1
    assert [i.lines for i in items if isinstance(i, QueryResult)] == [["B"]]


def test_heartbeat_focus_and_legacy_lines():
    dec = ObserverDecoder()
    focus = json.dumps(
        {"kind": "unit", "type": "UNIT_BUILDER", "name": "建造者"}, ensure_ascii=False
    )
    items = dec.feed_many(
        [
            f"{PREFIX}{MARKER}2|1|hb|hb|0|1/1|v=2;turn=55;player=1;active=1;waiting=1,3",
            f"{PREFIX}{MARKER}2|2|fo|focus|0|1/1|{escape(focus)}",
            f"{PREFIX}{MARKER}" + json.dumps({"kind": "snapshot", "turn": 3}),
            "unrelated line",
            f"{PREFIX}{MARKER}2|broken",
        ]
    )
    assert isinstance(items[0], Heartbeat) and items[0].data["turn"] == 55
    assert isinstance(items[1], FocusUpdate) and items[1].data["name"] == "建造者"
    assert isinstance(items[2], LegacySnapshot) and items[2].data["turn"] == 3
    assert dec.bad_frames == 1


# ---------------------------------------------------------------------------
# Generated mod: read-only lint
# ---------------------------------------------------------------------------


def test_lint_rejects_the_raw_cities_query_and_accepts_the_sanitized_one():
    raw = om.lint_read_only(lq.build_cities_query())
    assert any("RemoveAt" in i.text for i in raw)
    assert om.lint_read_only(om.sanitize(lq.build_cities_query())) == []


@pytest.mark.parametrize(
    "snippet",
    [
        "UnitManager.RequestOperation(u, op, {})",
        "UI.RequestPlayerOperation(me, op, {})",
        "pCity:GetBuildQueue():RemoveAt(0)",
        "Players[me]:GetTreasury():ChangeGoldBalance(5)",
        "Network.SendChat('hi')",
        "LuaEvents.Foo()",
        "ExposedMembers.X = 1",
        "Game.SetProperty('k', 1)",
        "local f = loadstring('x')",
        "io.open('a')",
        "os.execute('x')",
        "ContextPtr:SetHide(true)",
    ],
)
def test_lint_rejects_state_changing_calls(snippet):
    assert om.lint_read_only(snippet), snippet


def test_lint_ignores_comments_but_not_strings():
    assert (
        om.lint_read_only("-- UI.RequestPlayerOperation() in a comment\nlocal x = 1")
        == []
    )
    assert om.lint_read_only("--[[ Network.Send() ]] local y = 2") == []
    code = 'local s = "-- not a comment" UnitManager.RequestOperation(1)'
    assert om.lint_read_only(code)


def test_whole_mod_passes_lint_and_excludes_victory_progress():
    assert om.lint_mod_sources() == []
    names = [s.name for s in om.CATALOG]
    assert "victory_progress" not in names and len(names) == len(set(names))
    lua = om.generate_lua()
    assert "RemoveAt" not in om.strip_lua_comments(lua)
    assert "Map.GetUnitsAt(" in lua  # only inside the visibility wrapper
    assert om.strip_lua_comments(lua).count("Map.GetUnitsAt(") == 1


def test_build_is_deterministic_and_refuses_on_lint_failure(tmp_path):
    a = om.build_mod(tmp_path / "a")
    b = om.build_mod(tmp_path / "b")
    assert a.ok and a.fingerprint == b.fingerprint == om.expected_fingerprint()
    assert om.installed_fingerprint(tmp_path / "a") == a.fingerprint
    modinfo = (tmp_path / "a" / om.MODINFO_NAME).read_text(encoding="utf-8")
    assert (
        "<AffectsSavedGames>0</AffectsSavedGames>" in modinfo and om.MOD_ID in modinfo
    )

    bad = (
        om.QuerySpec(
            "evil",
            lambda: 'UI.RequestPlayerOperation(0, 1, {})\nprint("---END---")',
            1.0,
            10.0,
        ),
    )
    report = om.build_mod(tmp_path / "c", bad)
    assert not report.ok
    assert not (tmp_path / "c").exists()


def test_install_replaces_only_our_own_folder(tmp_path):
    build = tmp_path / "build"
    om.build_mod(build)
    mods = tmp_path / "Mods"
    dest = om.install_mod(build, mods)
    assert om.installed_fingerprint(dest) == om.expected_fingerprint()
    om.install_mod(build, mods)  # reinstall over our own copy is fine
    foreign = tmp_path / "Mods2" / om.MOD_FOLDER
    foreign.mkdir(parents=True)
    (foreign / "something.txt").write_text("x")
    with pytest.raises(FileExistsError):
        om.install_mod(build, tmp_path / "Mods2")


# ---------------------------------------------------------------------------
# Generated mod running in Lua 5.1 against the fake game
# ---------------------------------------------------------------------------


def _run_mod(catalog=om.CATALOG, ticks: int = 80, setup: str = ""):
    """Load the generated mod into Lua 5.1 with the fake game; ``setup`` runs just before it."""
    pytest.importorskip("lupa")
    ruleset_stubs = pytest.importorskip("ruleset_stubs")
    from lupa import lua51

    lua = lua51.LuaRuntime(unpack_returned_tuples=True)
    g = lua.globals()
    printed: list[str] = []
    g.print = lambda *values: printed.append("\t".join(str(v) for v in values))
    profile = ruleset_stubs.GATHERING_STORM

    def lua_set(names):
        return lua.table_from({n: True for n in names})

    g.MISSING = lua_set(profile.missing_methods)
    g.MISSING_TABLES = lua_set(profile.missing_tables)
    g.MISSING_ROWS = lua_set(profile.missing_rows)
    g.MISSING_ENUMS = lua_set(profile.missing_enums)
    g.TRACKED = lua_set(ruleset_stubs.EXPANSION_METHODS)
    lua.execute(ruleset_stubs.STUB_LUA)
    lua.execute(
        """
        HANDLERS = {}
        UPDATE = nil
        Events = setmetatable({}, {__index = function(t, k)
            local e = {Add = function(fn) HANDLERS[k] = HANDLERS[k] or {}; table.insert(HANDLERS[k], fn) end}
            rawset(t, k, e)
            return e
        end})
        ContextPtr = {SetHide = function(self, v) HIDDEN = v end, SetUpdate = function(self, fn) UPDATE = fn end}
        function fire(name, ...) for _, fn in ipairs(HANDLERS[name] or {}) do fn(...) end end
        """
    )
    if setup:
        lua.execute(setup)
    lua.execute(om.generate_lua(catalog))
    for _ in range(ticks):
        g.UPDATE(0.25)
    return lua, g, printed


def test_mod_runs_in_lua51_without_any_state_changing_call():
    lua, g, printed = _run_mod()
    assert g.HIDDEN is False  # unhidden so the update callback ticks
    assert g.CALLS.REQUEST is None
    dec = ObserverDecoder()
    items = dec.feed_many(printed)
    assert dec.bad_frames == 0 and dec.dropped == 0
    results = {i.name: i for i in items if isinstance(i, QueryResult)}
    assert set(results) == {s.name for s in om.CATALOG}
    assert any(isinstance(i, Heartbeat) for i in items)
    ov = lq.parse_overview_response(results["overview"].lines)
    assert ov.turn == 42

    store = GameStore()
    store.ingest_lua_lines(printed)
    for name in (
        "overview",
        "cities",
        "units",
        "diplomacy",
        "policies",
        "governors",
        "resources",
    ):
        assert name in store.sections, (name, store.errors.get(name))

    # Events re-queue work: a local turn begin schedules every query again.
    before = len(printed)
    lua.eval("fire")("LocalPlayerTurnBegin")
    for _ in range(80):
        g.UPDATE(0.25)
    after = dec.feed_many(printed[before:])
    assert any(getattr(i, "name", "") == "turn_begin" for i in after)
    assert {i.name for i in after if isinstance(i, QueryResult)} >= {
        "overview",
        "cities",
        "units",
    }


def test_mod_splits_long_utf8_lines_safely():
    text = "长" * 700 + "|%~|" + "城" * 700
    spec = om.QuerySpec(
        "long", lambda: f'print("{text}")\nprint("---END---")', 1.0, 999.0
    )
    _, _, printed = _run_mod((spec,), ticks=8)
    assert all(len(line.encode("utf-8")) < 2000 for line in printed)
    (res,) = [
        i for i in ObserverDecoder().feed_many(printed) if isinstance(i, QueryResult)
    ]
    assert res.lines == [text] and res.complete


def test_mod_reports_query_errors_without_breaking():
    spec = om.QuerySpec(
        "broken", lambda: 'local x = nil\nprint(x.y)\nprint("---END---")', 1.0, 999.0
    )
    ok = om.QuerySpec("fine", lambda: 'print("A|1")\nprint("---END---")', 1.0, 999.0)
    _, _, printed = _run_mod((spec, ok), ticks=8)
    results = {
        i.name: i
        for i in ObserverDecoder().feed_many(printed)
        if isinstance(i, QueryResult)
    }
    assert results["broken"].error and results["fine"].lines == ["A|1"]


# ---------------------------------------------------------------------------
# The in-game 局势速览 panel
# ---------------------------------------------------------------------------

# The game's UI side of the panel: controls that record what is done to them,
# the launch bar, notifications, a war with Egypt and enemy units near the
# cities, one of them on a plot the player cannot see.
_PANEL_ENV = r"""
local function control(name)
    local c = {name = name, texts = {}, callbacks = {}}
    function c:SetText(s) self.text = s; self.texts[#self.texts + 1] = s end
    function c:SetHide(h) self.hidden = h end
    function c:SetSizeX(w) self.width = w end
    function c:RegisterCallback(kind, fn) self.callbacks[kind] = fn end
    function c:CalculateInternalSize() self.sized = (self.sized or 0) + 1 end
    return c
end
Controls = setmetatable({}, {__index = function(t, k)
    local c = control(k)
    rawset(t, k, c)
    return c
end})
Mouse = {eLClick = 1}
KeyEvents = {KeyDown = 1, KeyUp = 2}
Keys = {VK_ESCAPE = 27, VK_RETURN = 13}
function click(c) c.callbacks[Mouse.eLClick]() end
function key(messageType, k)
    return {GetMessageType = function() return messageType end, GetKey = function() return k end}
end

-- The launch bar: six buttons of its own, 50 px each.
STACK = control("ButtonStack")
STACK.children = {"tech", "civics", "government", "religion", "great_people", "great_works"}
function STACK:CalculateSize() self.calculated = true end
function STACK:GetSizeX() return 50 * #self.children end
BACKING = {
    ["/InGame/LaunchBar/LaunchBacking"] = control("LaunchBacking"),
    ["/InGame/LaunchBar/LaunchBackingTile"] = control("LaunchBackingTile"),
    ["/InGame/LaunchBar/LaunchBarDropShadow"] = control("LaunchBarDropShadow"),
}
BUILT = {}
function ContextPtr:LookUpControl(path)
    if path == "/InGame/LaunchBar/ButtonStack" then return STACK end
    return BACKING[path]
end
function ContextPtr:BuildInstanceForControl(name, instance, parent)
    BUILT[#BUILT + 1] = name
    parent.children[#parent.children + 1] = name
    if name == "LaunchBarItem" then
        instance.LaunchItemButton = control("LaunchItemButton")
        LAUNCH = instance
    else
        instance.Pin = control("Pin")
    end
end
function ContextPtr:SetInputHandler(fn, consume) INPUT = fn end
LuaEvents = {LaunchBar_Resize = function(w) RESIZED = w end}

-- Notifications: what blocks the end of the turn.
EndTurnBlockingTypes = {NO_ENDTURN_BLOCKING = 0, ENDTURN_BLOCKING_PRODUCTION = 5,
    ENDTURN_BLOCKING_GIVE_INFLUENCE_TOKEN = 9, ENDTURN_BLOCKING_GOVERNOR_APPOINTMENT = 11}
local function notification(msg, blocking, dismissed)
    return {GetMessage = function() return msg end, GetEndTurnBlocking = function() return blocking end,
        IsDismissed = function() return dismissed end, GetTypeName = function() return "NOTIFICATION" end}
end
NOTIFICATIONS = {
    [101] = notification("选择生产项目", 5, false),
    [102] = notification("选择生产项目", 5, false),
    [103] = notification("已经处理过的事", 5, true),
    [104] = notification("伟人可以招募了", 0, false),
    [105] = notification("派遣使者", 9, false),
}
NotificationManager = {
    GetList = function(pid) return {101, 102, 103, 104, 105} end,
    Find = function(pid, nid) return NOTIFICATIONS[nid] end,
}

-- At war with Egypt (1); barbarians are player 63.
for id, p in pairs(Players) do rawset(p, "GetID", function() return id end) end
local baseDiplomacy = Players[0].GetDiplomacy
rawset(Players[0], "GetDiplomacy", function(self)
    return setmetatable({IsAtWarWith = function(_, other) return other == 1 end}, {__index = baseDiplomacy(self)})
end)
Players[63] = {GetID = function() return 63 end, IsBarbarian = function() return true end,
    IsAlive = function() return true end, IsMajor = function() return false end}
PlayerManager = {GetAliveMajors = function() return {Players[0], Players[1], Players[3]} end}

-- Units near Roma (10,10) and Ostia (14,10).
local function unit(owner)
    return setmetatable({GetOwner = function() return owner end, GetType = function() return 0 end}, {
        __index = function(_, k)
            if k:find("^Get") then return function() return 0 end end
            return function() return false end
        end})
end
UNITS_AT = {
    ["9,8"] = {unit(63)},   -- barbarian, 2 tiles from Roma
    ["16,12"] = {unit(1)},  -- Egypt (at war), 2 tiles from Ostia
    ["11,10"] = {unit(3)},  -- Greece (at peace): no threat
    ["8,10"] = {unit(63)},  -- barbarian on a plot the player cannot see
}
LOOKED = {}
rawset(Map, "GetUnitsAt", function(x, y)
    LOOKED[x .. "," .. y] = true
    local list = UNITS_AT[x .. "," .. y]
    if list == nil then return nil end
    return {Units = function(self)
        local i = 0
        return function() i = i + 1; return list[i] end
    end}
end)
rawset(PlayersVisibility[0], "IsVisible", function(_, x, y) return not (x == 8 and y == 10) end)

-- The era panel's numbers: no countdown yet, the era ends between turns 50 and 60.
local eras = Game.GetEras()
rawset(eras, "GetNextEraCountdown", function() return -1 end)
rawset(eras, "GetCurrentEraMinimumEndTurn", function() return 50 end)
rawset(eras, "GetCurrentEraMaximumEndTurn", function() return 60 end)
GlobalParameters = {NEXT_ERA_TURN_COUNTDOWN = 10}
"""

# A quiet turn: peace, nothing blocking, cities content, nothing piled up.
_CALM = r"""
UNITS_AT = {}
NotificationManager.GetList = function() return {} end
local atWar = Players[0].GetDiplomacy
rawset(Players[0], "GetDiplomacy", function(self)
    return setmetatable({IsAtWarWith = function() return false end}, {__index = atWar(self)})
end)
rawset(Players[0], "GetTreasury", function() return {GetGoldBalance = function() return 120 end,
    GetGoldYield = function() return 10 end, GetTotalMaintenance = function() return 4 end} end)
rawset(Players[0], "GetGovernors", function() return {GetGovernorPoints = function() return 2 end,
    GetGovernorPointsSpent = function() return 2 end} end)
rawset(Players[0], "GetInfluence", function() return {GetTokensToGive = function() return 0 end} end)
for _, c in Players[0]:GetCities():Members() do
    rawset(c, "GetGrowth", function() return {GetFoodSurplus = function() return 2 end,
        GetTurnsUntilGrowth = function() return 3 end, GetHousing = function() return 10 end,
        GetAmenities = function() return 3 end, GetAmenitiesNeeded = function() return 2 end} end)
    rawset(c, "GetCulturalIdentity", function() return {GetLoyaltyPerTurn = function() return 1 end,
        GetLoyalty = function() return 100 end} end)
end
"""


def _panel(extra: str = ""):
    """The mod after the game view has loaded and the first reads are done (20 s)."""
    lua, g, printed = _run_mod(ticks=4, setup=_PANEL_ENV + extra)
    lua.eval("fire")("LoadGameViewStateDone")
    for _ in range(76):
        g.UPDATE(0.25)
    return lua, g, printed


def _digest_lines(extra: str = "") -> tuple[list[str], object]:
    lua, g, _ = _panel(extra)
    lua.execute("click(LAUNCH.LaunchItemButton)")
    return g.Controls.DigestBody.text.split("[NEWLINE]"), g


def _tag(s: str) -> str:
    return f"[COLOR:ResGoldLabelCS]{s}[ENDCOLOR]"


def test_panel_button_joins_the_launch_bar_once():
    lua, g, _ = _panel()
    lua.eval("fire")("LoadGameViewStateDone")  # a second load event adds nothing
    assert list(g.BUILT.values()) == ["LaunchBarItem", "LaunchBarPinInstance"]
    width = 50 * 8  # the bar's six buttons, ours and its pin
    assert g.STACK.calculated and g.RESIZED == width
    backing = g.BACKING
    assert backing["/InGame/LaunchBar/LaunchBacking"].width == width + 116
    assert backing["/InGame/LaunchBar/LaunchBackingTile"].width == width - 20
    assert backing["/InGame/LaunchBar/LaunchBarDropShadow"].width == width
    assert g.Controls.DigestPanel.hidden is None  # starts hidden (XML), untouched
    assert g.CALLS.REQUEST is None


def test_panel_digest_shows_what_this_turn_needs():
    lua, g, _ = _panel()
    lua.execute("click(LAUNCH.LaunchItemButton)")
    controls = g.Controls
    assert controls.DigestPanel.hidden is False
    assert controls.DigestTitle.text == "局势速览 · 第 42 回合 · Medieval Era"
    lines = controls.DigestBody.text.split("[NEWLINE]")

    def red(s):
        return f"[COLOR_Civ6Red]{s}[ENDCOLOR]"

    # One sentence on where things stand, one on what to do first: threats
    # before the end-turn chores, which come in a few words of their own.
    assert lines[0] == _tag("局势：") + (
        "正和Egypt交战，Roma、Ostia附近有敌军；2 座城，"
        "离黄金时代还差 8 分（本时代还剩 10–18 回合）。"
    )
    assert lines[1] == _tag("建议：") + "先守住Roma、Ostia，再给城市选生产、派使者。"
    assert lines[2] == ""
    assert lines[3] == (
        "[ICON_Science]25.5  [ICON_Culture]18.5  [ICON_Gold]500（+30）"
        "  [ICON_Faith]12.5（+2.5）  [ICON_Favor]45"
    )
    assert lines[4] == "研究：Pottery（3 回合）    市政：Craftsmanship（6 回合）"
    # The era ends no sooner than the countdown the game always runs first.
    assert lines[5] == (
        "时代分 12（黑暗线 10 · 黄金线 20）：离黄金时代还差 8 分（本时代还剩 10–18 回合）"
    )

    def section(title):
        start = lines.index(_tag(f"【{title}】")) + 1
        end = lines.index("", start) if "" in lines[start:] else len(lines)
        return lines[start:end]

    # The game's own words for what blocks the end of the turn, each once;
    # dismissed and non-blocking notifications are left out.
    assert section("结束回合前要做") == [
        "[ICON_Bullet]选择生产项目",
        "[ICON_Bullet]派遣使者",
    ]
    # One line per kind of problem, every city named (nothing cut off);
    # envoys are already a blocker, so they are not repeated as a note.
    assert section("值得注意") == [
        "[ICON_Bullet]忠诚度在下降：Roma（每回合 -3.5）、Ostia（每回合 -3.5）",
        "[ICON_Bullet]宜居度不够：Roma（1/2）、Ostia（1/2）",
        "[ICON_Bullet]住房满了，长人会变慢：Roma（7/6）",
        "[ICON_Bullet]有 1 个总督头衔还没用",
    ]
    assert "……" not in controls.DigestBody.text
    assert section("城市 2 座")[0] == " · ".join(
        [
            "Roma [ICON_Citizen]7",
            "[ICON_Production]Warrior 4 回合",
            "[ICON_Food]5 回合后长人",
            red("[ICON_Housing]7/6"),
            red("[ICON_Amenities]1/2"),
            red("忠诚 77.5（-3.5/回合）"),
        ]
    )
    # Threats: only hostile units on plots the player can see.
    assert section("军情") == [
        red("交战中：Egypt"),
        red("Roma附近：蛮族Warrior（2 格）"),
        red("Ostia附近：EgyptWarrior（2 格）"),
        "单位 1 个：Warrior×1",
    ]
    assert (
        g.LOOKED["9,8"] and g.LOOKED["8,10"] is None
    )  # never looked at the hidden plot
    assert controls.DigestScroll.sized >= 1
    assert g.CALLS.REQUEST is None


def test_panel_summary_on_a_quiet_turn_says_there_is_nothing_urgent():
    lines, _ = _digest_lines(_CALM)
    assert lines[0] == _tag("局势：") + (
        "没有战事；2 座城，离黄金时代还差 8 分（本时代还剩 10–18 回合）。"
    )
    assert (
        lines[1] == _tag("建议：") + "没有急事，按计划发展；可以想想下一个区域或奇观。"
    )
    assert _tag("【值得注意】") not in lines


def test_panel_summary_puts_problems_in_order_and_spending_after_them():
    # Peace, but a dark age ahead, gold piling up and an idle governor title.
    dark = r"""
    rawset(Game.GetEras(), "GetPlayerCurrentScore", function() return 4 end)
    rawset(Players[0], "GetTreasury", function() return {GetGoldBalance = function() return 650 end,
        GetGoldYield = function() return 20 end, GetTotalMaintenance = function() return 4 end} end)
    """
    lines, _ = _digest_lines(_CALM + dark)
    assert lines[0] == _tag("局势：") + (
        "没有战事；2 座城，时代分还差 6 分才能避开黑暗时代（本时代还剩 10–18 回合）。"
    )
    assert (
        lines[1]
        == _tag("建议：") + "先多拿时代分，避开黑暗时代，再花掉攒下的 650 金币。"
    )


def test_panel_lists_every_city_and_groups_their_problems():
    many = r"""
    local roma = nil
    for _, c in Players[0]:GetCities():Members() do roma = roma or c end
    local list = {}
    for i = 1, 15 do
        list[i] = setmetatable({GetName = function() return "City" .. i end,
            GetBuildQueue = function() return {GetSize = function() return 0 end} end}, {__index = roma})
    end
    rawset(Players[0], "GetCities", function() return {Members = function() return ipairs(list) end} end)
    """
    lines, _ = _digest_lines(_CALM + many)
    names = "、".join(f"City{i}" for i in range(1, 16))
    assert lines[1] == _tag("建议：") + "给City1、City2、City3 等 15 座城选生产。"
    assert f"[ICON_Bullet]没有在生产：{names}" in lines
    start = lines.index(_tag("【城市 15 座】")) + 1
    assert [line.split(" ")[0] for line in lines[start : start + 15]] == [
        f"City{i}" for i in range(1, 16)
    ]


@pytest.mark.parametrize(
    "culture, turns",
    [
        # The game's civics tree asks GetTurnsToProgressCivic first.
        ("rawset(c, 'GetTurnsToProgressCivic', function() return 4 end)", "4"),
        # Neither turn count works: worked out from cost, progress and culture.
        (
            "rawset(c, 'GetTurnsToProgressCivic', function() return -1 end)\n"
            "rawset(c, 'GetTurnsLeftOnCurrentCivic', function() error('not here') end)",
            "2",
        ),
    ],
)
def test_panel_civic_turns_have_fallbacks(culture, turns):
    setup = f"""
    local base = Players[0].GetCulture
    local c = base(Players[0])
    {culture}
    rawset(Players[0], "GetCulture", function() return c end)
    """
    lines, _ = _digest_lines(setup)
    assert lines[4].endswith(f"市政：Craftsmanship（{turns} 回合）")


def test_panel_depth_buttons_ask_the_mentor_and_say_so():
    lua, g, printed = _panel()
    controls = g.Controls
    # Every button is labelled from the Lua too, not only by the XML.
    assert controls.DigestAsk.text == "请导师分析本回合"
    assert controls.DigestRefresh.text == "刷新"
    assert [controls[n].text for n in ("DepthFast", "DepthNormal", "DepthDeep")] == [
        "快",
        "中",
        "深",
    ]
    assert controls.DigestStatus.text.startswith("只显示你自己看得到的信息")
    lua.execute("click(LAUNCH.LaunchItemButton)")
    before = len(printed)
    lua.execute("click(Controls.DepthFast)")
    lua.execute("click(Controls.DepthFast)")  # the same again right away: sent once
    assert controls.DigestStatus.text.startswith("已请导师把思考深度调成“快”")
    lua.execute("click(Controls.DepthDeep)")  # a different level goes at once
    for _ in range(16):  # four seconds later the same level may go again
        g.UPDATE(0.25)
    lua.execute("click(Controls.DepthDeep)")
    items = ObserverDecoder().feed_many(printed[before:])
    asks = [(i.name, i.data) for i in items if isinstance(i, ObserverEvent)]
    assert asks == [
        ("depth", {"level": "fast"}),
        ("depth", {"level": "deep"}),
        ("depth", {"level": "deep"}),
    ]
    events = GameStore().ingest_lua_lines(printed[before:])
    assert [e.data for e in events if e.kind == "depth"] == [
        {"level": "fast"},
        {"level": "deep"},
        {"level": "deep"},
    ]
    assert g.CALLS.REQUEST is None


# The mouse over a 4x2 map: (0,0) is the player's tile with iron, a mine and
# an Egyptian unit; (1,0) is unexplored; (2,0) was seen once but is out of view
# now, with iron the player cannot see yet.
_CURSOR_ENV = r"""
CURSOR = 0
OVER_WORLD = true
rawset(UI, "GetCursorPlotID", function() return CURSOR end)
UIManager = {GetMouseOverWorld = function() return OVER_WORLD end}
GameInfo.Terrains = {[0] = {Name = "Grassland"}}
rawset(Map.GetPlotByIndex(2), "GetResourceType", function() return 0 end)
rawset(PlayersVisibility[0], "IsRevealed", function(_, x, y) return not (x == 1 and y == 0) end)
rawset(PlayersVisibility[0], "IsVisible", function(_, x, y) return x == 0 and y == 0 end)
local iron = GameInfo.Resources["RESOURCE_IRON"].Hash
rawset(Players[0], "GetResources", function() return {IsResourceVisible = function(_, h)
    return h ~= iron or CURSOR == 0 end} end)
local egyptian = setmetatable({GetOwner = function() return 1 end, GetType = function() return 0 end,
    GetMaxDamage = function() return 100 end, GetDamage = function() return 30 end}, {})
LOOKED = {}
rawset(Map, "GetUnitsAt", function(x, y)
    LOOKED[x .. "," .. y] = true
    if x ~= 0 or y ~= 0 then return nil end
    return {Units = function() local done = false; return function()
        if done then return nil end; done = true; return egyptian end end}
end)
"""


def _cursor_frames(printed: list[str]) -> list[dict]:
    return [
        i.data
        for i in ObserverDecoder().feed_many(printed)
        if isinstance(i, FocusUpdate) and i.name == "cursor"
    ]


def test_cursor_reports_the_resting_tile_as_the_player_sees_it():
    lua, g, printed = _run_mod(ticks=8, setup=_CURSOR_ENV)
    (own,) = _cursor_frames(printed)
    assert own == {
        "x": 0,
        "y": 0,
        "visible": True,
        "terrain": "Grassland",
        "resource": "Iron",
        "improvement": "Mine",
        "owner": "你",
        "units": ["Egypt的Warrior（生命 70）"],
    }

    def rest_on(plot: int, ticks: int = 4) -> list[dict]:
        before = len(printed)
        g.CURSOR = plot
        for _ in range(ticks):
            g.UPDATE(0.25)
        return _cursor_frames(printed[before:])

    assert rest_on(3, ticks=2) == []  # passing over a tile says nothing
    assert rest_on(1) == [{"x": 1, "y": 0, "seen": False}]  # unexplored: only where
    (seen_before,) = rest_on(2)
    assert seen_before["visible"] is False and "resource" not in seen_before
    assert "units" not in seen_before and not g.LOOKED["2,0"]
    assert rest_on(2, ticks=40) == []  # still resting there: not repeated
    g.OVER_WORLD = False
    assert rest_on(0) == []  # the mouse is over a panel
    g.OVER_WORLD = True
    assert len(rest_on(0)) == 1
    assert g.CALLS.REQUEST is None


def test_store_keeps_the_cursor_tile_apart_from_the_selection():
    _, _, printed = _run_mod(ticks=8, setup=_CURSOR_ENV)
    store = GameStore()
    events = store.ingest_lua_lines(printed)
    assert not [e for e in events if e.kind == "focus"]  # the mouse is no event
    assert store.focus is None or store.focus == {}
    assert store.knows_cursor()
    line = store.cursor_line()
    assert line.startswith("玩家光标所在地块：(0,0) Grassland，")
    for part in (
        "资源 Iron",
        "改良 Mine",
        "属于 你",
        "单位：Egypt的Warrior（生命 70）",
    ):
        assert part in line


def test_panel_closes_with_escape_and_leaves_other_keys_alone():
    lua, g, _ = _panel()
    escape_up = "INPUT(key(KeyEvents.KeyUp, Keys.VK_ESCAPE))"
    assert lua.eval(escape_up) is False  # closed: Esc still opens the game menu
    lua.execute("click(LAUNCH.LaunchItemButton)")
    assert lua.eval("INPUT(key(KeyEvents.KeyUp, Keys.VK_RETURN))") is False
    assert lua.eval("INPUT(key(KeyEvents.KeyDown, Keys.VK_ESCAPE))") is False
    assert g.Controls.DigestPanel.hidden is False
    assert lua.eval(escape_up) is True
    assert g.Controls.DigestPanel.hidden is True
    lua.execute("click(LAUNCH.LaunchItemButton)")  # the button toggles too
    lua.execute("click(LAUNCH.LaunchItemButton)")
    assert g.Controls.DigestPanel.hidden is True
    lua.execute("click(LAUNCH.LaunchItemButton)")
    lua.execute("click(Controls.DigestClose)")
    assert g.Controls.DigestPanel.hidden is True


def test_panel_asks_the_mentor_once_and_refreshes_the_data_for_it():
    lua, g, printed = _panel()
    lua.execute("click(LAUNCH.LaunchItemButton)")
    before = len(printed)
    lua.execute("click(Controls.DigestAsk)")
    lua.execute("click(Controls.DigestAsk)")  # a second click right away is not sent
    assert g.Controls.DigestStatus.text == "刚请过导师，稍等回答。"
    for _ in range(40):  # ten seconds
        g.UPDATE(0.25)
    lua.execute("click(Controls.DigestAsk)")
    assert g.Controls.DigestStatus.text.startswith("已请导师分析第 42 回合")
    items = ObserverDecoder().feed_many(printed[before:])
    asks = [i for i in items if isinstance(i, ObserverEvent)]
    assert [(i.name, i.data) for i in asks] == [("analyze_request", {"turn": 42})] * 2
    # The request makes the mod read everything again, so the mentor answers
    # from this moment's data.
    reasons = {i.name: i.reason for i in items if isinstance(i, QueryResult)}
    assert {reasons[n] for n in ("overview", "notifications", "cities", "units")} == {
        "analyze"
    }
    assert g.CALLS.REQUEST is None


def test_open_panel_follows_game_events_without_redrawing_every_tick():
    lua, g, _ = _panel()
    fire = lua.eval("fire")
    body = g.Controls.DigestBody
    fire("CityProductionChanged", 0, 65536)  # closed: nothing to redraw
    for _ in range(4):
        g.UPDATE(0.25)
    assert len(body.texts) == 0
    lua.execute("click(LAUNCH.LaunchItemButton)")
    assert len(body.texts) == 1
    for _ in range(8):
        g.UPDATE(0.25)
    assert len(body.texts) == 1  # nothing changed
    fire("UnitMoveComplete", 1, 7, 16, 12)
    fire("TreasuryChanged", 0)
    for _ in range(4):
        g.UPDATE(0.25)
    assert len(body.texts) == 2  # both events, one redraw
    lua.execute("click(Controls.DigestRefresh)")
    assert len(body.texts) == 3


def test_panel_xml_has_every_control_the_lua_uses():
    root = ET.fromstring(om.generate_xml().encode("utf-8"))
    assert root.get("Name") == om.CONTEXT
    ids = {e.get("ID") for e in root.iter() if e.get("ID")}
    code = om.strip_lua_comments(om.generate_lua())
    used = set(re.findall(r"Controls\.(\w+)", code))
    depth = set(re.findall(r'id = "(\w+)"', code))  # Controls[d.id]
    assert depth == {"DepthFast", "DepthNormal", "DepthDeep"}
    used |= depth
    assert used and used <= ids, used - ids
    # Buttons with text use the game's text button styles: ButtonControl
    # showed none in game.
    buttons = {e.get("ID"): e for e in root.iter("GridButton")}
    assert set(buttons) == {"DigestRefresh", "DigestAsk"} | depth
    for button in buttons.values():
        assert button.get("Style") in {
            "MainButton",
            "ButtonLightWeight",
            "ButtonLightweightSmall",
        }
        assert button.get("String")
    instances = {e.get("Name"): e for e in root.findall("Instance")}
    assert set(re.findall(r'BuildInstanceForControl\("(\w+)"', code)) == set(instances)
    button = instances["LaunchBarItem"].find("Button")
    assert button.get("ID") == "LaunchItemButton"
    panel = next(e for e in root.iter() if e.get("ID") == "DigestPanel")
    assert panel.get("Hidden") == "1"


def test_every_runtime_allowance_is_still_needed():
    code = om.generate_lua()
    assert [a for a in om.RUNTIME_ALLOW if a not in code] == []


# ---------------------------------------------------------------------------
# Store and briefing
# ---------------------------------------------------------------------------


def test_store_events_status_and_focus():
    store = GameStore()
    lines = [
        f"{PREFIX}{MARKER}2|1|ev|players|0|1/1|"
        + escape(
            json.dumps(
                {
                    "me": 0,
                    "players": [
                        {"id": 0, "human": True, "name": "我"},
                        {"id": 3, "human": True, "name": "老王", "civ": "希腊"},
                    ],
                },
                ensure_ascii=False,
            )
        ),
        f"{PREFIX}{MARKER}2|2|hb|hb|0|1/1|v=2;turn=12;player=0;active=0;waiting=3",
        f"{PREFIX}{MARKER}2|3|ev|turn_begin|0|1/1|" + escape('{"turn":12}'),
        f"{PREFIX}{MARKER}2|4|ev|war|0|1/1|" + escape('{"from":3,"to":0}'),
        f"{PREFIX}{MARKER}2|5|fo|focus|0|1/1|"
        + escape(
            json.dumps(
                {
                    "kind": "city",
                    "name": "罗马",
                    "pop": 5,
                    "x": 1,
                    "y": 2,
                    "producing": "UNIT_SETTLER",
                },
                ensure_ascii=False,
            )
        ),
    ]
    events = store.ingest_lua_lines(lines)
    assert [e.kind for e in events] == ["local_turn_begin", "war", "focus"]
    assert store.turn == 12 and store.local_player == 0
    assert store.waiting_on() == [3]
    status = store.status_line()
    assert (
        "第12回合" in status and "老王（希腊）" in status and "你已结束回合" in status
    )
    assert "罗马" in store.focus_line() and "UNIT_SETTLER" in store.focus_line()


def test_store_passes_the_panels_analysis_request_on():
    store = GameStore()
    before = time.time()
    payload = escape(json.dumps({"turn": 42}))
    (ev,) = store.ingest_lua_lines(
        [f"{PREFIX}{MARKER}2|1|ev|analyze_request|0|1/1|{payload}"]
    )
    assert ev.kind == "analyze_request" and ev.data == {"turn": 42}
    assert before <= ev.at <= time.time()  # when it arrived: fresher data comes after


def test_store_keeps_last_good_section_on_error():
    store = GameStore()
    good, seq = _query_lines(1, "policies", 1, ["GOV|GOVERNMENT_CHIEFDOM|酋邦"])
    store.ingest_lua_lines(good)
    assert "policies" in store.sections
    bad = [
        f"{PREFIX}{MARKER}2|{seq}|qb|policies|2|1/1|turn=43;reason=x",
        f"{PREFIX}{MARKER}2|{seq + 1}|qe|policies|2|1/1|n=0;err=boom",
    ]
    store.ingest_lua_lines(bad)
    assert store.errors["policies"] == "boom"
    assert "policies" in store.sections  # previous text kept


def test_turn_clock_feeds_store_without_mod():
    store = GameStore(local_player=1)
    events = store.ingest_net_lines(
        ["Game Turn: 30", "Player 2 set TurnActive 1", "Player 1 set TurnActive 1"]
    )
    assert store.turn == 30
    assert any(e.data.get("event") == "turn_started" for e in events)
    assert store.waiting_on() == [2]
    assert "联机日志回合钟" in store.status_line()


def test_fit_blocks_cuts_low_priority_sections_first():
    blocks = [
        ("status", "S" * 100),
        ("overview", "O" * 500),
        ("cities", "C\n" * 2000),
        ("units", "U" * 300),
    ]
    text = fit_blocks(blocks, 1500)
    assert text.startswith("S" * 100) and "O" * 500 in text
    assert "后略" in text and len(text) < 1700
    assert "单位" in text  # the omitted section is named


def test_briefing_without_any_data_says_so(tmp_path):
    store = GameStore()
    builder = BriefingBuilder(store, logs_dir=tmp_path)
    text = asyncio.run(builder.build(max_chars=4000))
    assert "实时状态" in text and "读不到" in text


def test_briefing_keeps_slow_sections_without_age_and_names_the_source():
    store = GameStore()
    lines, _ = _query_lines(1, "policies", 1, ["GOV|GOVERNMENT_CHIEFDOM|酋邦"])
    store.ingest_lua_lines(lines)
    store.sections["policies"].updated_at = time.time() - 30
    ctx = asyncio.run(BriefingBuilder(store).build_context(max_chars=4000))
    # No heartbeat: this is what the mod read last, and the player is told so.
    assert ctx.source == "mod_stale"
    assert ctx.label == "Mod 最后一次读到的数据（不到 1 分钟前，可能过时）"
    # Slow sections carry no age, so the start of the prompt stays the same
    # from one question to the next (prompt caching).
    assert ctx.stable.startswith("【政体与政策】\n")
    assert "【政体与政策】" not in ctx.live
    assert ctx.live_message().startswith(
        "实时局势（只含玩家自己能看到的信息）：\n数据来源：Mod 最后一次读到的数据"
    )
    assert ctx.text.startswith("对局背景（只含玩家自己能看到的信息，变化较慢）：\n")
    assert asyncio.run(BriefingBuilder(store).build(max_chars=4000)) == ctx.text


def test_briefing_from_the_running_mod_ages_only_the_live_sections():
    _, _, printed = _run_mod()
    store = GameStore()
    store.ingest_lua_lines(printed)
    ctx = asyncio.run(BriefingBuilder(store).build_context(max_chars=20000))
    assert ctx.source == "mod"
    assert ctx.label == "Mod 实时读取的游戏数据（第 42 回合）"
    assert ctx.stable and "秒前" not in ctx.stable
    assert re.search(r"【[^】]+】（\d+秒前）", ctx.live)
    assert ctx.live_message(extra_source="游戏截图").splitlines()[1] == (
        "数据来源：Mod 实时读取的游戏数据（第 42 回合），加上游戏截图"
    )
