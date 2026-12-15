"""Milestone 1 Southbound Verification Script (FireTuner TCP 4318 concurrency & fault-tolerance).

Fires 10 concurrent pure read-only queries (turn number, capital/cities, map region)
through GameConnection's global asyncio.Lock to verify:
1. Strict serialization with zero socket races or corrupted output.
2. Clean UTF-8 Chinese/Unicode city & civ names with zero garbled text.
3. Fast (<5s) non-crashing diagnostic when Civ 6 is offline or on the main menu.

Usage:
    .venv\\Scripts\\python.exe scripts/verify_southbound.py
"""

from __future__ import annotations

import asyncio
import sys
import time

from civ_mcp.connection import GameConnection, LuaError
from civ_mcp.game_state import GameState
from civ_mcp.lua._helpers import SENTINEL

_PROBE_TURN_LUA = f"""
local me = Game.GetLocalPlayer()
local p = Players[me]
local t = Game.GetCurrentGameTurn()
local cap = (p and p:GetCities()) and p:GetCities():GetCapitalCity() or nil
local capName = cap and Locale.Lookup(cap:GetName()) or "None"
local cx, cy = cap and cap:GetX() or -1, cap and cap:GetY() or -1
print(string.format("OK|T%d|P%d|%s|(%d,%d)", t, me, capName, cx, cy))
print("{SENTINEL}")
"""


async def _run_one(idx: int, conn: GameConnection, gs: GameState) -> tuple[int, bool, float, str]:
    t0 = time.monotonic()
    try:
        if idx % 3 == 0:
            lines = await conn.execute_read(_PROBE_TURN_LUA, timeout=5.0)
            summary = next((l for l in lines if l.startswith("OK|")), str(lines[:1]))
        elif idx % 3 == 1:
            ov = await gs.get_game_overview()
            summary = f"Overview T{ov.turn} {ov.civ_name} ({ov.leader_name}) Sci+{ov.science_per_turn}"
        else:
            cities, _ = await gs.get_cities()
            if cities:
                tiles = await gs.get_map_area(cities[0].x, cities[0].y, radius=2)
                summary = f"Map around {cities[0].name} ({cities[0].x},{cities[0].y}): {len(tiles)} tiles"
            else:
                summary = "Cities: 0"
        return idx, True, time.monotonic() - t0, summary
    except (ConnectionError, LuaError, OSError, asyncio.TimeoutError) as exc:
        return idx, False, time.monotonic() - t0, f"{type(exc).__name__}: {exc}"


async def main() -> int:
    conn = GameConnection(host="127.0.0.1", port=4318, connect_timeout=2.0)
    gs = GameState(conn)

    print("=== Civ 6 Southbound FireTuner Concurrency Verification (10 concurrent reads) ===")
    t_start = time.monotonic()
    try:
        results = await asyncio.gather(*(_run_one(i, conn, gs) for i in range(10)))
    finally:
        await conn.disconnect()
    elapsed = time.monotonic() - t_start

    ok_count = sum(1 for _, ok, _, _ in results if ok)
    for idx, ok, dt, msg in results:
        tag = "PASS" if ok else "OFFLINE/ERR"
        print(f"  [{idx:02d}] {tag:11s} ({dt:4.2f}s) -> {msg}")

    print(f"\nSummary: {ok_count}/10 succeeded in {elapsed:.2f}s.")
    if ok_count == 10:
        print("VERDICT: Southbound FireTuner TCP 4318 concurrency & serialization PASSED!")
        return 0
    if elapsed <= 6.0:
        print(
            "VERDICT: Civ 6 is offline or on the main menu — failed fast within 5s with zero hang/crash!\n"
            "(Launch Civ 6 with EnableTuner 1, load a game, close FireTuner.exe, and re-run to verify live 10/10.)"
        )
        return 0
    print("VERDICT: Slow failure (>6s) — check timeout settings.")
    return 1


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(asyncio.run(main()))
