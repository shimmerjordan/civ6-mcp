"""Read-only ``.Civ6Save`` header & multiplayer/singleplayer save timeline parser.

Extracts structured game setup metadata directly from the uncompressed header
section of ``.Civ6Save`` files without launching the game or using FireTuner.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from civ_mcp.sources.paths import get_saves_root_dir

_HEADER_SCAN_LIMIT = 65536
_ZLIB_MAGIC = b"\x78\x9c"
_TOKEN_RE = re.compile(rb"[A-Z][A-Z0-9_]{4,64}")
_TURN_RE = re.compile(r"(\d{3,4})$")


@dataclass(frozen=True)
class SaveMetadata:
    """Parsed metadata from a single ``.Civ6Save`` file."""

    path: Path
    name: str
    category: str  # "multi_auto", "multi", "single_auto", "single", "multi_prev", "other"
    turn: int | None
    modified_at: datetime
    size_bytes: int
    valid_magic: bool
    ruleset: str | None = None
    game_speed: str | None = None
    map_size: str | None = None
    difficulty: str | None = None
    era: str | None = None
    header_civ: str | None = None
    header_leader: str | None = None


def _clean_loc_token(token: str, prefix: str, suffix: str = "_NAME") -> str:
    val = token
    if val.startswith(prefix):
        val = val[len(prefix) :]
    if suffix and val.endswith(suffix):
        val = val[: -len(suffix)]
    return val.replace("_", " ").title()


def _extract_turn_from_name(stem: str) -> int | None:
    m = _TURN_RE.search(stem)
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def _classify_category(path: Path, saves_root: Path) -> str:
    try:
        rel_parts = [p.lower() for p in path.relative_to(saves_root).parts[:-1]]
    except ValueError:
        return "other"
    if rel_parts[:3] == ["multi", "auto", "prev"]:
        return "multi_prev"
    if rel_parts[:2] == ["multi", "auto"]:
        return "multi_auto"
    if rel_parts[:1] == ["multi"]:
        return "multi"
    if rel_parts[:2] == ["single", "auto"]:
        return "single_auto"
    if rel_parts[:1] == ["single"]:
        return "single"
    return "/".join(rel_parts) or "other"


def parse_save_header(path: Path, saves_root: Path | None = None) -> SaveMetadata:
    """Parse uncompressed header tokens from a ``.Civ6Save`` file."""
    stat = path.stat()
    modified_at = datetime.fromtimestamp(stat.st_mtime)
    category = _classify_category(path, saves_root) if saves_root else "other"

    with path.open("rb") as f:
        head = f.read(_HEADER_SCAN_LIMIT)

    valid_magic = head.startswith(b"CIV6")
    # The header carries plain strings before the main compressed chunk.
    # Civ6 saves often have a tiny zlib block around ~2KB followed by localized
    # strings and then the main zlib payload around ~25KB+. Scanning up to 64KB
    # safely captures all header identifiers without touching gameplay blobs.
    scan_bytes = head
    tokens = [m.group(0).decode("ascii") for m in _TOKEN_RE.finditer(scan_bytes)]

    ruleset = next((t for t in tokens if t.startswith("RULESET_")), None)
    game_speed = next((t for t in tokens if t.startswith("GAMESPEED_")), None)
    map_size = next((t for t in tokens if t.startswith("MAPSIZE_")), None)

    diff_tok = next(
        (t for t in tokens if t.startswith("LOC_DIFFICULTY_") and t.endswith("_NAME")),
        None,
    )
    era_tok = next(
        (t for t in tokens if t.startswith("LOC_ERA_") and t.endswith("_NAME")),
        None,
    )
    header_civ = next(
        (
            t
            for t in tokens
            if t.startswith("CIVILIZATION_")
            and not t.startswith("CIVILIZATION_LEVEL_")
        ),
        None,
    )
    header_leader = next(
        (t for t in tokens if t.startswith("LEADER_") and t != "LEADER_DEFAULT"),
        None,
    )

    return SaveMetadata(
        path=path,
        name=path.stem,
        category=category,
        turn=_extract_turn_from_name(path.stem),
        modified_at=modified_at,
        size_bytes=stat.st_size,
        valid_magic=valid_magic,
        ruleset=ruleset,
        game_speed=_clean_loc_token(game_speed, "GAMESPEED_", "") if game_speed else None,
        map_size=_clean_loc_token(map_size, "MAPSIZE_", "") if map_size else None,
        difficulty=_clean_loc_token(diff_tok, "LOC_DIFFICULTY_") if diff_tok else None,
        era=_clean_loc_token(era_tok, "LOC_ERA_") if era_tok else None,
        header_civ=header_civ,
        header_leader=header_leader,
    )


def list_save_metadata(
    saves_root: Path | None = None,
    *,
    mode: str = "all",
    include_prev: bool = False,
    limit: int = 15,
) -> list[SaveMetadata]:
    """List and parse recent ``.Civ6Save`` files under ``Saves/Multi`` and ``Saves/Single``.

    Args:
        saves_root: Root Saves directory (auto-discovered if omitted).
        mode: ``"all"`` | ``"multi"`` | ``"single"``.
        include_prev: Include ``auto/prev`` archived saves.
        limit: Maximum number of saves returned (newest first).
    """
    root = saves_root or get_saves_root_dir()
    if not root.exists():
        return []

    search_dirs: list[Path] = []
    if mode in ("all", "multi"):
        search_dirs.extend([root / "Multi" / "auto", root / "Multi"])
        if include_prev:
            search_dirs.append(root / "Multi" / "auto" / "prev")
    if mode in ("all", "single"):
        search_dirs.extend([root / "Single" / "auto", root / "Single"])
        if include_prev:
            search_dirs.append(root / "Single" / "auto" / "prev")

    seen: set[Path] = set()
    files: list[Path] = []
    for d in search_dirs:
        if not d.exists() or not d.is_dir():
            continue
        for p in d.glob("*.Civ6Save"):
            rp = p.resolve()
            if rp not in seen:
                seen.add(rp)
                files.append(p)

    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)

    results: list[SaveMetadata] = []
    for p in files[: max(1, limit)]:
        try:
            results.append(parse_save_header(p, root))
        except OSError:
            continue
    return results


def format_save_timeline(
    saves_root: Path | None = None,
    *,
    mode: str = "all",
    include_prev: bool = False,
    limit: int = 12,
) -> str:
    """Format a human/LLM-readable save timeline report."""
    root = saves_root or get_saves_root_dir()
    if not root.exists():
        return f"Civ 6 Saves directory not found at: {root}"

    saves = list_save_metadata(
        root, mode=mode, include_prev=include_prev, limit=limit
    )
    if not saves:
        return f"No .Civ6Save files found under {root} (mode={mode})."

    latest = saves[0]
    lines = [
        f"Civ 6 Save Timeline ({root})",
        f"Latest Save: {latest.name} [{latest.category}] | Modified: {latest.modified_at:%Y-%m-%d %H:%M:%S}",
    ]
    meta_bits = []
    if latest.turn is not None:
        meta_bits.append(f"Turn {latest.turn}")
    if latest.era:
        meta_bits.append(f"Era: {latest.era}")
    if latest.game_speed:
        meta_bits.append(f"Speed: {latest.game_speed}")
    if latest.map_size:
        meta_bits.append(f"Map: {latest.map_size}")
    if latest.difficulty:
        meta_bits.append(f"Difficulty: {latest.difficulty}")
    if latest.ruleset:
        meta_bits.append(f"Ruleset: {latest.ruleset}")
    if latest.header_civ:
        civ_str = latest.header_civ.replace("CIVILIZATION_", "").replace("_", " ").title()
        if latest.header_leader:
            ldr_str = latest.header_leader.replace("LEADER_", "").replace("_", " ").title()
            meta_bits.append(f"Header Civ: {civ_str} ({ldr_str})")
        else:
            meta_bits.append(f"Header Civ: {civ_str}")
    if meta_bits:
        lines.append("Setup: " + " | ".join(meta_bits))

    lines.append("")
    lines.append(f"Recent Saves ({len(saves)}):")
    for s in saves:
        turn_s = f"T{s.turn}" if s.turn is not None else "T?"
        era_s = f" ({s.era})" if s.era else ""
        size_kb = s.size_bytes // 1024
        lines.append(
            f"  - [{s.category}] {s.name} | {turn_s}{era_s} | {size_kb} KB | {s.modified_at:%Y-%m-%d %H:%M:%S}"
        )
    return "\n".join(lines)
