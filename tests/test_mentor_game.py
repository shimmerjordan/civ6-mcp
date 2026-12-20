"""Voice mentor: observer protocol, generated mod, game store and briefing."""

from __future__ import annotations

import asyncio
import json
import time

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


def _run_mod(catalog=om.CATALOG, ticks: int = 80):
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


def test_briefing_with_mod_sections_lists_them_with_age():
    store = GameStore()
    lines, _ = _query_lines(1, "policies", 1, ["GOV|GOVERNMENT_CHIEFDOM|酋邦"])
    store.ingest_lua_lines(lines)
    store.sections["policies"].updated_at = time.time() - 30
    text = asyncio.run(BriefingBuilder(store).build(max_chars=4000))
    assert "【政体与政策】（30秒前）" in text
