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
from civ_mcp.sources.gemini_delegate import (
    build_gemini_headless_cmd,
    delegate_analysis_to_gemini_cli,
    find_gemini_cli,
)
from civ_mcp.sources.logs import format_log_telemetry
from civ_mcp.sources.matches import (
    ActiveAdvisorContext,
    MatchArchiveMeta,
    archive_current_match,
    delete_archived_match,
    format_matches_and_turns,
    get_available_turns,
    group_saves_by_campaign,
    list_archived_matches,
    load_active_context,
    rename_archived_match,
    save_active_context,
)
from civ_mcp.sources.observer import format_observer_snapshot, read_observer_state
from civ_mcp.sources.saves import (
    DeepSaveSnapshot,
    format_save_inspection,
    format_save_timeline,
    list_save_metadata,
    parse_save_deep,
)
from civ_mcp.sources.screen import VALID_REGIONS, CaptureResult, capture_game_screen_sync

__all__ = [
    "ActiveAdvisorContext",
    "CaptureResult",
    "DeepSaveSnapshot",
    "MatchArchiveMeta",
    "VALID_REGIONS",
    "archive_current_match",
    "build_advisor_briefing",
    "build_gemini_headless_cmd",
    "capture_game_screen_sync",
    "delegate_analysis_to_gemini_cli",
    "delete_archived_match",
    "find_gemini_cli",
    "format_log_telemetry",
    "format_matches_and_turns",
    "format_observer_snapshot",
    "format_save_inspection",
    "format_save_timeline",
    "format_sources_status",
    "get_available_turns",
    "group_saves_by_campaign",
    "list_archived_matches",
    "list_save_metadata",
    "load_active_context",
    "parse_save_deep",
    "probe_all_sources",
    "read_observer_state",
    "rename_archived_match",
    "save_active_context",
]
