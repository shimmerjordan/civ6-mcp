"""Multi-source read-only data acquisition for Civilization VI.

Supports multiplayer-safe, client-side advisory across multiple independent
channels without requiring FireTuner or mutating game state:

1. ``tuner_probe`` — Non-destructive MP-aware FireTuner probe (when enabled).
2. ``observer``    — Optional UI-only client mod snapshots from ``Lua.log``.
3. ``logs``        — Native Civ 6 turn CSV/log telemetry with fair-play fog-of-war scoping.
4. ``saves``       — ``.Civ6Save`` header & Multi/Single autosave timeline parser.
5. ``screen``      — Non-intrusive live window capture + HUD region crops + optional OCR.
6. ``advisor``     — Unified multi-source aggregator and strategic briefing formatter.
"""

from civ_mcp.sources.advisor import (
    build_advisor_briefing,
    format_sources_status,
    probe_all_sources,
)
from civ_mcp.sources.logs import format_log_telemetry
from civ_mcp.sources.observer import format_observer_snapshot, read_observer_state
from civ_mcp.sources.saves import format_save_timeline, list_save_metadata
from civ_mcp.sources.screen import VALID_REGIONS, CaptureResult, capture_game_screen_sync

__all__ = [
    "CaptureResult",
    "VALID_REGIONS",
    "build_advisor_briefing",
    "capture_game_screen_sync",
    "format_log_telemetry",
    "format_observer_snapshot",
    "format_save_timeline",
    "format_sources_status",
    "list_save_metadata",
    "probe_all_sources",
    "read_observer_state",
]
