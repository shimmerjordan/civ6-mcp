"""Read-only ``.Civ6Save`` binary header, 64KB-framed zlib body parser & save timeline.

Extracts both uncompressed header metadata (including exact binary ``GAME_TURN``
for manual localized saves and local saving player civilization/leader) AND
decompresses the 64KB-framed ``zlib`` game-state stream to recover active
player/city-state rosters, per-player ``CityManager`` city lists, and city
coordinates — requiring zero Mods and zero FireTuner connectivity.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import re
import struct
import zlib

from civ_mcp.settings import VALID_LOG_SCOPES, default_log_scope
from civ_mcp.sources.paths import get_saves_root_dir

_HEADER_SCAN_LIMIT = 262144  # 256 KB covers full uncompressed header before main body
_ZLIB_BODY_MARKER = b"\x00\x00\x01\x00\x78\x9c"  # 65536-byte framed zlib body start
_BINARY_TURN_KEY = bytes.fromhex("9d2ce6bd020000000000000000000000")
_CITY_STRUCT_SIG = bytes.fromhex("abf8813a00000000e8553feb00000000768e0f7f")
_CITY_COORD_SIG = bytes.fromhex("57c3a591")

_TOKEN_RE = re.compile(rb"[A-Z][A-Z0-9_]{4,72}")
_AUTOSAVE_TURN_RE = re.compile(r"(\d{3,4})$")
_MANUAL_TURN_RE = re.compile(r"(?:^|[\s_\-])(\d{1,4})(?:[\s_\-]|$)")

# Small in-process LRU cache keyed by (resolved_path, mtime_ns, size_bytes)
_DEEP_SAVE_CACHE: OrderedDict[tuple[str, int, int], DeepSaveSnapshot] = OrderedDict()
_DEEP_CACHE_MAX = 4


@dataclass(frozen=True)
class SaveMetadata:
    """Parsed metadata from a single ``.Civ6Save`` file header."""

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
    game_modes: tuple[str, ...] = ()


@dataclass(frozen=True)
class SaveActorSlot:
    """Civilization / City-State slot declared in the ``.Civ6Save`` header."""

    civ_type: str
    display_civ: str
    civ_level: str  # "FULL_CIV" | "CITY_STATE" | "FREE_CITIES" | "OTHER"
    leader_type: str | None = None


@dataclass(frozen=True)
class SaveCityRecord:
    """Single active city extracted from the decompressed ``.Civ6Save`` body."""

    city_key: str
    city_name: str
    cluster_index: int
    is_captured_flag: bool
    x: int | None = None
    y: int | None = None
    founder_pid: int | None = None


@dataclass(frozen=True)
class DeepSaveSnapshot:
    """Decompressed ``.Civ6Save`` inspection snapshot (header + 64KB-framed zlib body)."""

    meta: SaveMetadata
    decompressed_bytes: int
    chunk_count: int
    actors: tuple[SaveActorSlot, ...]
    city_clusters: tuple[tuple[SaveCityRecord, ...], ...]
    city_coords: dict[str, tuple[int, int]]
    total_cities: int


def _clean_loc_token(token: str, prefix: str, suffix: str = "_NAME") -> str:
    val = token
    if val.startswith(prefix):
        val = val[len(prefix) :]
    if suffix and val.endswith(suffix):
        val = val[: -len(suffix)]
    return val.replace("_", " ").title()


def clean_city_key(raw_key: str) -> str:
    """Normalize ``LOC_CITY_NAME_POKROVKA`` or custom UTF-8 city names for display."""
    s = raw_key.strip().rstrip("\x00")
    if s.startswith("LOC_CITY_NAME_"):
        s = s[len("LOC_CITY_NAME_") :]
        if s.endswith("_NAME"):
            s = s[:-5]
        return s.replace("_", " ").title()
    return s


def _extract_turn_from_header_bytes(head: bytes) -> int | None:
    """Read the exact 32-bit integer ``GAME_TURN`` property from a ``.Civ6Save`` header."""
    idx = head.find(_BINARY_TURN_KEY)
    if idx != -1 and idx + len(_BINARY_TURN_KEY) + 4 <= len(head):
        val = struct.unpack_from("<I", head, idx + len(_BINARY_TURN_KEY))[0]
        if 0 < val < 20000:
            return int(val)
    return None


def _extract_turn_from_name(stem: str) -> int | None:
    m = _AUTOSAVE_TURN_RE.search(stem)
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            return None
    # Fallback for localized manual saves such as "托米丽司 86 公元1100年"
    for m2 in _MANUAL_TURN_RE.finditer(stem):
        try:
            val = int(m2.group(1))
            if 1 <= val <= 5000:
                return val
        except ValueError:
            continue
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
    """Parse uncompressed header tokens & binary turn field from a ``.Civ6Save`` file."""
    stat = path.stat()
    modified_at = datetime.fromtimestamp(stat.st_mtime)
    category = _classify_category(path, saves_root) if saves_root else "other"

    with path.open("rb") as f:
        head = f.read(_HEADER_SCAN_LIMIT)

    valid_magic = head.startswith(b"CIV6")
    body_idx = head.find(_ZLIB_BODY_MARKER)
    scan_bytes = head[:body_idx] if body_idx > 0 else head
    tokens = [m.group(0).decode("ascii") for m in _TOKEN_RE.finditer(scan_bytes)]

    ruleset = next((t for t in tokens if t.startswith("RULESET_")), None)
    game_speed = next(
        (t for t in tokens if t.startswith("GAMESPEED_") and not t.endswith("_NAME")),
        None,
    )
    map_size = next(
        (t for t in tokens if t.startswith("MAPSIZE_") and not t.endswith("_NAME")),
        None,
    )

    diff_tok = next(
        (t for t in tokens if t.startswith("LOC_DIFFICULTY_") and t.endswith("_NAME")),
        None,
    )
    raw_diff = next(
        (t for t in tokens if t.startswith("DIFFICULTY_") and not t.endswith("_NAME")),
        None,
    )
    era_tok = next(
        (t for t in tokens if t.startswith("LOC_ERA_") and t.endswith("_NAME")),
        None,
    )
    raw_era = next(
        (t for t in tokens if t.startswith("ERA_") and not t.endswith("_NAME")),
        None,
    )

    # First CIVILIZATION_* and LEADER_* in the save header always belong to the
    # local player who wrote the save (even in multi-human MP client auto-saves!).
    header_civ = next(
        (
            t
            for t in tokens
            if t.startswith("CIVILIZATION_")
            and not t.startswith("CIVILIZATION_LEVEL_")
            and not t.endswith(("_NAME", "_DESCRIPTION", "_ADJECTIVE"))
        ),
        None,
    )
    header_leader = next(
        (
            t
            for t in tokens
            if t.startswith("LEADER_")
            and t != "LEADER_DEFAULT"
            and not t.endswith(("_NAME", "_DESCRIPTION"))
        ),
        None,
    )

    modes: list[str] = []
    for t in tokens:
        if t.startswith("GAMEMODE_") and not t.endswith(("_NAME", "_DESCRIPTION")):
            clean_m = _clean_loc_token(t, "GAMEMODE_", "")
            if clean_m not in modes:
                modes.append(clean_m)

    turn = _extract_turn_from_header_bytes(scan_bytes)
    if turn is None:
        turn = _extract_turn_from_name(path.stem)

    difficulty = (
        _clean_loc_token(diff_tok, "LOC_DIFFICULTY_")
        if diff_tok
        else (_clean_loc_token(raw_diff, "DIFFICULTY_", "") if raw_diff else None)
    )
    era = (
        _clean_loc_token(era_tok, "LOC_ERA_")
        if era_tok
        else (_clean_loc_token(raw_era, "ERA_", "") if raw_era else None)
    )

    return SaveMetadata(
        path=path,
        name=path.stem,
        category=category,
        turn=turn,
        modified_at=modified_at,
        size_bytes=stat.st_size,
        valid_magic=valid_magic,
        ruleset=ruleset,
        game_speed=_clean_loc_token(game_speed, "GAMESPEED_", "") if game_speed else None,
        map_size=_clean_loc_token(map_size, "MAPSIZE_", "") if map_size else None,
        difficulty=difficulty,
        era=era,
        header_civ=header_civ,
        header_leader=header_leader,
        game_modes=tuple(modes),
    )


def _parse_header_actors(header_bytes: bytes) -> tuple[SaveActorSlot, ...]:
    """Extract major civilizations and city-states declared in the uncompressed header."""
    tokens = [m.group(0).decode("ascii") for m in _TOKEN_RE.finditer(header_bytes)]
    actors: list[SaveActorSlot] = []
    seen_civs: set[str] = set()

    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if (
            tok.startswith("CIVILIZATION_")
            and not tok.startswith("CIVILIZATION_LEVEL_")
            and not tok.endswith(("_NAME", "_DESCRIPTION", "_ADJECTIVE"))
        ):
            level = "FULL_CIV"
            leader: str | None = None
            # Look ahead briefly for CIVILIZATION_LEVEL_* and LEADER_* before next CIVILIZATION_*
            for j in range(i + 1, min(n, i + 45)):
                nxt = tokens[j]
                if (
                    nxt.startswith("CIVILIZATION_")
                    and not nxt.startswith("CIVILIZATION_LEVEL_")
                    and not nxt.endswith(("_NAME", "_DESCRIPTION", "_ADJECTIVE"))
                ):
                    break
                if nxt.startswith("CIVILIZATION_LEVEL_"):
                    level = nxt[len("CIVILIZATION_LEVEL_") :]
                elif (
                    leader is None
                    and nxt.startswith("LEADER_")
                    and not nxt.endswith(("_NAME", "_DESCRIPTION"))
                    and "JULIUS_CAESAR" not in nxt  # skip DLC capability list strings
                ):
                    leader = nxt
            if tok not in seen_civs and tok != "CIVILIZATION_BARBARIAN":
                seen_civs.add(tok)
                actors.append(
                    SaveActorSlot(
                        civ_type=tok,
                        display_civ=_clean_loc_token(tok, "CIVILIZATION_", ""),
                        civ_level=level,
                        leader_type=leader,
                    )
                )
        i += 1
    return tuple(actors)


def decompress_civ6save_body(raw: bytes) -> tuple[bytes, int]:
    """Decompress the 64KB-framed ``zlib`` game-state stream inside a ``.Civ6Save`` file.

    Firaxis ``.Civ6Save`` files store the main serialized ``GameCore`` state as a
    single ``zlib`` deflate stream split into 64 KB (``0x10000``) chunks, each
    prefixed by a 4-byte little-endian chunk byte length.

    Returns ``(decompressed_bytes, chunk_count)``. Returns ``(b"", 0)`` if the
    file is a synthetic stub or lacks a framed compressed body.
    """
    mpos = raw.find(_ZLIB_BODY_MARKER)
    if mpos == -1:
        # Fallback for tiny saves whose entire compressed body is < 64 KB:
        # look for [4B len][78 9c] after offset 4096 where len reaches near EOF.
        search_from = min(len(raw), 4096)
        idx = search_from
        while True:
            zpos = raw.find(b"\x78\x9c", idx)
            if zpos == -1 or zpos < 4:
                return b"", 0
            clen = struct.unpack_from("<I", raw, zpos - 4)[0]
            if 512 <= clen <= 0x10000 and zpos + clen >= len(raw) - 128:
                mpos = zpos - 4
                break
            idx = zpos + 2

    decomp = zlib.decompressobj()
    out = bytearray()
    pos = mpos
    chunks = 0
    total_len = len(raw)

    while pos + 4 <= total_len and not decomp.eof:
        clen = struct.unpack_from("<I", raw, pos)[0]
        if clen == 0 or clen > 0x20000 or pos + 4 + clen > total_len:
            break
        try:
            out.extend(decomp.decompress(raw[pos + 4 : pos + 4 + clen]))
        except zlib.error:
            break
        pos += 4 + clen
        chunks += 1

    return bytes(out), chunks


def _extract_cities_from_body(
    body: bytes,
) -> tuple[tuple[tuple[SaveCityRecord, ...], ...], dict[str, tuple[int, int]]]:
    """Extract active ``CityManager`` clusters and city ``(x, y)`` coordinates from save body."""
    if not body:
        return (), {}

    # 1. Extract known city coordinates & founder PIDs from _CITY_COORD_SIG (57c3a591)
    coords_by_key: dict[str, tuple[int, int]] = {}
    founder_by_key: dict[str, int] = {}
    idx = 0
    body_len = len(body)
    while True:
        p = body.find(_CITY_COORD_SIG, idx)
        if p == -1:
            break
        idx = p + 4
        if p < 17 or p + 20 > body_len:
            continue
        x, y, founder_pid, _ = struct.unpack_from("<IIII", body, p - 17)
        slen = struct.unpack_from("<I", body, p + 16)[0]
        if 0 <= x < 256 and 0 <= y < 256 and 1 <= slen <= 128 and p + 20 + slen <= body_len:
            ckey = body[p + 20 : p + 20 + slen].decode("utf-8", errors="replace").rstrip("\x00")
            coords_by_key[ckey] = (int(x), int(y))
            if 0 <= founder_pid < 64:
                founder_by_key.setdefault(ckey, int(founder_pid))

    # 2. Extract all active cities in Player serialization order via _CITY_STRUCT_SIG.
    # Cities belonging to the same Player's CityManager are ~22-25 KB apart;
    # transitions between distinct Players are > 80 KB apart.
    raw_entries: list[tuple[int, str, bool]] = []
    idx = 0
    sig_len = len(_CITY_STRUCT_SIG)
    while True:
        p = body.find(_CITY_STRUCT_SIG, idx)
        if p == -1:
            break
        idx = p + sig_len
        if idx + 21 > body_len:
            continue
        cap_flag = struct.unpack_from("<I", body, idx)[0] != 0
        slen = struct.unpack_from("<I", body, idx + 17)[0]
        if 1 <= slen <= 128 and idx + 21 + slen <= body_len:
            ckey = body[idx + 21 : idx + 21 + slen].decode("utf-8", errors="replace").rstrip("\x00")
            raw_entries.append((p, ckey, cap_flag))

    clusters: list[list[SaveCityRecord]] = []
    prev_offset = -1
    for p, ckey, cap_flag in raw_entries:
        if not clusters or (p - prev_offset) > 80_000:
            clusters.append([])
        c_idx = len(clusters) - 1
        xy = coords_by_key.get(ckey)
        clusters[-1].append(
            SaveCityRecord(
                city_key=ckey,
                city_name=clean_city_key(ckey),
                cluster_index=c_idx,
                is_captured_flag=cap_flag,
                x=xy[0] if xy else None,
                y=xy[1] if xy else None,
                founder_pid=founder_by_key.get(ckey),
            )
        )
        prev_offset = p

    display_coords = {clean_city_key(k): v for k, v in coords_by_key.items()}
    return tuple(tuple(c) for c in clusters), display_coords


def parse_save_deep(
    path: Path,
    saves_root: Path | None = None,
) -> DeepSaveSnapshot:
    """Parse header AND decompress the 64KB-framed zlib body of a ``.Civ6Save`` (cached)."""
    resolved = path.resolve()
    stat = resolved.stat()
    cache_key = (str(resolved), stat.st_mtime_ns, stat.st_size)
    cached = _DEEP_SAVE_CACHE.get(cache_key)
    if cached is not None:
        _DEEP_SAVE_CACHE.move_to_end(cache_key)
        return cached

    meta = parse_save_header(resolved, saves_root)
    raw = resolved.read_bytes()
    body_pos = raw.find(_ZLIB_BODY_MARKER)
    hdr_bytes = raw[:body_pos] if body_pos > 0 else raw[: min(len(raw), _HEADER_SCAN_LIMIT)]
    actors = _parse_header_actors(hdr_bytes)
    body, chunk_count = decompress_civ6save_body(raw)
    clusters, city_coords = _extract_cities_from_body(body)
    total_cities = sum(len(c) for c in clusters)

    snap = DeepSaveSnapshot(
        meta=meta,
        decompressed_bytes=len(body),
        chunk_count=chunk_count,
        actors=actors,
        city_clusters=clusters,
        city_coords=city_coords,
        total_cities=total_cities,
    )
    _DEEP_SAVE_CACHE[cache_key] = snap
    while len(_DEEP_SAVE_CACHE) > _DEEP_CACHE_MAX:
        _DEEP_SAVE_CACHE.popitem(last=False)
    return snap


def map_save_clusters_to_pids(
    deep_save: DeepSaveSnapshot,
    *,
    anchor_cities_by_pid: dict[int, set[str]] | None = None,
    expected_counts_by_pid: dict[int, int] | None = None,
    known_pids_ordered: list[int] | None = None,
    civ_names_by_pid: dict[int, str] | None = None,
) -> dict[int, tuple[SaveCityRecord, ...]]:
    """Deterministically assign each ``CityManager`` cluster in ``deep_save`` to a ``player_id``.

    Uses four complementary signals while enforcing strict 1-to-1 monotonic ``player_id`` order:
    1. Direct City-State name match (1-city cluster whose city name matches a City-State's civ name).
    2. Anchor city names known from ``Governors.csv`` / ``Game_Religion.csv``.
    3. Non-captured major-civ ``founder_pid`` embedded in the save body (``57c3a591``).
    4. Strictly ascending ``player_id`` order + ``num_cities`` count from ``Player_Stats.csv``.
    """
    clusters = deep_save.city_clusters
    if not clusters:
        return {}

    anchors = {
        pid: {c.lower() for c in names}
        for pid, names in (anchor_cities_by_pid or {}).items()
    }
    counts = expected_counts_by_pid or {}
    civ_names = {pid: name.lower() for pid, name in (civ_names_by_pid or {}).items()}
    cs_actor_names = {
        a.display_civ.lower() for a in deep_save.actors if a.civ_level == "CITY_STATE"
    }

    cluster_to_pid: dict[int, int] = {}
    used_pids: set[int] = set()

    # Pass 0: Match 1-city City-State clusters directly by City-State name
    name_to_cs_pid = {cname: pid for pid, cname in civ_names.items()}
    for ci, cl in enumerate(clusters):
        if len(cl) == 1:
            cname_low = cl[0].city_name.lower()
            if cname_low in name_to_cs_pid and name_to_cs_pid[cname_low] not in used_pids:
                pid = name_to_cs_pid[cname_low]
                cluster_to_pid[ci] = pid
                used_pids.add(pid)

    # Pass 1: Log anchor cities (Governors / Religion) + non-City-State founder_pid,
    # strictly respecting monotonic serialization order (clusters serialize in ascending PID order!)
    last_major_pid = -1
    for ci, cl in enumerate(clusters):
        if ci in cluster_to_pid:
            last_major_pid = max(last_major_pid, cluster_to_pid[ci])
            continue
        if len(cl) == 1 and cl[0].city_name.lower() in cs_actor_names:
            continue
        cl_names_low = {c.city_name.lower() for c in cl} | {c.city_key.lower() for c in cl}
        matched_pid: int | None = None
        # Prefer anchor match whose PID > last_major_pid and whose expected city count is close/positive
        cand_anchor_pids = [
            pid
            for pid in sorted(anchors)
            if pid > last_major_pid
            and pid not in used_pids
            and (not counts or counts.get(pid, 0) > 0)
            and (anchors[pid] & cl_names_low)
        ]
        if cand_anchor_pids:
            exact_anc = [p for p in cand_anchor_pids if counts.get(p) == len(cl)]
            matched_pid = exact_anc[0] if exact_anc else cand_anchor_pids[0]
        if matched_pid is None:
            founder_votes = [
                c.founder_pid
                for c in cl
                if not c.is_captured_flag
                and c.founder_pid is not None
                and c.founder_pid > last_major_pid
                and c.founder_pid not in used_pids
                and (not counts or counts.get(c.founder_pid, 1) > 0)
            ]
            if founder_votes:
                cand = max(set(founder_votes), key=founder_votes.count)
                if not counts or counts.get(cand, 1) > 0:
                    matched_pid = cand
        if matched_pid is not None:
            cluster_to_pid[ci] = matched_pid
            used_pids.add(matched_pid)
            last_major_pid = matched_pid

    # Pass 2: Monotonic order & exact city-count matching for any remaining clusters
    if known_pids_ordered:
        alive_pids = [p for p in known_pids_ordered if counts.get(p, 1) > 0]
        for ci, cl in enumerate(clusters):
            if ci in cluster_to_pid:
                continue
            min_pid = max((cluster_to_pid[k] for k in cluster_to_pid if k < ci), default=-1)
            max_pid = min((cluster_to_pid[k] for k in cluster_to_pid if k > ci), default=999)
            candidates = [
                p
                for p in alive_pids
                if min_pid < p < max_pid and p not in used_pids
            ]
            exact = [p for p in candidates if counts.get(p) == len(cl)]
            chosen = exact[0] if len(exact) == 1 else (candidates[0] if len(candidates) == 1 else None)
            if chosen is not None:
                cluster_to_pid[ci] = chosen
                used_pids.add(chosen)

    # Fallback when no logs exist at all: if header_civ is slot 0, cluster 0 is P0
    if 0 not in cluster_to_pid and 0 not in used_pids and clusters and not known_pids_ordered:
        cluster_to_pid[0] = 0

    return {pid: clusters[ci] for ci, pid in cluster_to_pid.items()}


def list_save_metadata(
    saves_root: Path | None = None,
    *,
    mode: str = "all",
    include_prev: bool = False,
    limit: int = 15,
) -> list[SaveMetadata]:
    """List and parse recent ``.Civ6Save`` files under ``Saves/Multi`` and ``Saves/Single``."""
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
            meta_bits.append(f"Local Save Actor: {civ_str} ({ldr_str})")
        else:
            meta_bits.append(f"Local Save Actor: {civ_str}")
    if meta_bits:
        lines.append("Setup: " + " | ".join(meta_bits))
    if latest.game_modes:
        lines.append("Active Game Modes: " + ", ".join(latest.game_modes))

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


def format_save_inspection(
    save_name: str | None = None,
    *,
    saves_root: Path | None = None,
    logs_dir: Path | None = None,
    mode: str = "all",
    player: str | None = None,
    scope: str | None = None,
) -> str:
    """Deep-inspect a ``.Civ6Save`` file (decompressing its 64KB-framed zlib body) with fair-play scoping.

    Automatically cross-references ``City_BuildQueue.csv`` when the save turn
    matches the local logs so every local city's build item and coordinates are shown.
    """
    from civ_mcp.sources.logs import latest_stat_for_civ, read_log_telemetry

    sc = (scope or default_log_scope()).strip().lower()
    if sc not in VALID_LOG_SCOPES:
        sc = default_log_scope()

    root = saves_root or get_saves_root_dir()
    saves = list_save_metadata(root, mode=mode, include_prev=True, limit=40)
    if not saves:
        return f"No .Civ6Save files found under {root}."

    chosen_meta = saves[0]
    if save_name and save_name.strip():
        q = save_name.strip().lower().removesuffix(".civ6save")
        matched = next(
            (s for s in saves if s.name.lower() == q or q in s.name.lower()),
            None,
        )
        if matched is None:
            cand = Path(save_name).expanduser()
            if cand.exists() and cand.is_file():
                chosen_meta = parse_save_header(cand, root)
            else:
                return f"Save '{save_name}' not found under {root}. Call get_save_timeline() to list available saves."
        else:
            chosen_meta = matched

    deep = parse_save_deep(chosen_meta.path, root)
    m = deep.meta
    log_snap = read_log_telemetry(
        logs_dir=logs_dir,
        player_hint=player,
        save_header_civ=m.header_civ,
        as_of_turn=m.turn if (m.turn is not None and chosen_meta.category != "multi_prev") else None,
    )

    lines = [
        f"=== Civ 6 Deep Save Inspection: {m.name}.Civ6Save [{m.category}] ===",
        f"Turn: {m.turn if m.turn is not None else '?'} | Modified: {m.modified_at:%Y-%m-%d %H:%M:%S} | "
        f"File: {m.size_bytes // 1024} KB -> Decompressed Body: {deep.decompressed_bytes // 1024} KB ({deep.chunk_count} zlib chunks) | Scope: {sc.upper()}",
    ]

    setup_bits = [x for x in (m.game_speed, m.map_size, m.difficulty, m.era, m.ruleset) if x]
    if m.header_civ:
        actor_civ = _clean_loc_token(m.header_civ, "CIVILIZATION_", "")
        actor_ldr = _clean_loc_token(m.header_leader, "LEADER_", "") if m.header_leader else None
        setup_bits.append(f"Save Actor: {actor_civ}" + (f" ({actor_ldr})" if actor_ldr else ""))
    if setup_bits:
        lines.append("Game Setup: " + " | ".join(setup_bits))
    if m.game_modes:
        lines.append("Active Game Modes: " + ", ".join(m.game_modes))

    # Map CityManager clusters to PIDs
    anchors: dict[int, set[str]] = {}
    counts: dict[int, int] = {}
    ordered_pids: list[int] = []
    logs_align = (
        log_snap.available
        and chosen_meta.category != "multi_prev"
        and (
            m.turn is None
            or not log_snap.available_turns
            or (log_snap.available_turns[0] <= m.turn <= log_snap.available_turns[-1] + 1)
        )
    )
    cs_names: dict[int, str] = {}
    if logs_align:
        ordered_pids = sorted(
            pid for pid, p in log_snap.players.items() if not p.is_free_cities
        )
        # Only the LATEST governor owner of a city owns it (handles conquered cities like Istanbul!)
        city_latest_owner: dict[str, int] = {}
        for gv in log_snap.governors:
            pid = log_snap.civ_to_pid.get(gv.owner_civ)
            if pid is not None and gv.city_key != "NO CITY":
                city_latest_owner[gv.city_name] = pid
        for cname, pid in city_latest_owner.items():
            anchors.setdefault(pid, set()).add(cname)
        max_log_t = log_snap.latest_turn or 0
        for pid, p in log_snap.players.items():
            if p.is_city_state:
                cs_names[pid] = p.display_civ
            st = latest_stat_for_civ(log_snap, p.civ_type)
            if st is not None:
                # If a civ stopped flushing >1 turn before latest_turn, it was eliminated!
                counts[pid] = st.num_cities if st.turn >= max_log_t - 1 else 0

    cities_by_pid = map_save_clusters_to_pids(
        deep,
        anchor_cities_by_pid=anchors,
        expected_counts_by_pid=counts,
        known_pids_ordered=ordered_pids or None,
        civ_names_by_pid=cs_names,
    )

    # Index latest build queue row per city name when logs align
    builds_by_city: dict[str, str] = {}
    if logs_align:
        for b in log_snap.city_builds:
            rem = max(0.0, b.production_needed - b.current_production)
            eta = (
                f"~{max(1, int((rem + b.production_added - 0.01) // b.production_added))}t"
                if b.production_added > 0
                else "?"
            )
            builds_by_city[b.city_name.lower()] = (
                f"{b.current_item} ({b.current_production:.1f}/{b.production_needed:.0f}, +{b.production_added:.1f}/t, ETA {eta})"
            )

    local = log_snap.local_player if logs_align else None
    local_pid = local.player_id if local else 0

    # Local player's complete city list from the decompressed save body!
    my_cities = cities_by_pid.get(local_pid, ())
    if my_cities:
        who_lbl = local.label if local else (m.header_civ or f"Player {local_pid}")
        lines.append("")
        lines.append(f"--- Your Cities in Save ({who_lbl}: {len(my_cities)} cities) ---")
        for c in my_cities:
            xy_s = f" @ ({c.x},{c.y})" if c.x is not None and c.y is not None else ""
            cap_s = " [captured]" if c.is_captured_flag else ""
            bld_s = builds_by_city.get(c.city_name.lower())
            prod_s = f" | Building: {bld_s}" if bld_s else ""
            lines.append(f"  - {c.city_name}{xy_s}{cap_s}{prod_s}")

    # Co-op allies & met/all civilizations depending on scope
    if cities_by_pid and sc in ("fair", "all"):
        other_lines: list[str] = []
        for pid, clist in sorted(cities_by_pid.items()):
            if pid == local_pid:
                continue
            ident = log_snap.players.get(pid) if logs_align else None
            if sc == "fair" and logs_align and pid not in log_snap.met_player_ids:
                continue
            lbl = ident.label if ident else f"Player {pid}"
            if sc == "all" or (logs_align and pid in log_snap.team_ally_ids) or (ident and ident.is_city_state):
                c_names = ", ".join(
                    f"{c.city_name}{f'({c.x},{c.y})' if c.x is not None else ''}"
                    for c in clist[:10]
                )
                other_lines.append(f"  - {lbl} ({len(clist)}): {c_names}")
            else:
                # Fair-play for met rivals: report city count from save without exposing hidden fog-of-war city coordinates
                other_lines.append(f"  - {lbl}: {len(clist)} cities")
        if other_lines:
            lines.append("")
            lines.append("--- Other Visible Civilizations & City-States in Save ---")
            lines.extend(other_lines)

    # City-states declared in save header (only in all mode or when no logs exist, to preserve fog-of-war)
    cs_actors = [a for a in deep.actors if a.civ_level == "CITY_STATE"]
    if sc == "all" and cs_actors:
        lines.append("")
        lines.append(
            f"City-States in Save Setup ({len(cs_actors)}): "
            + ", ".join(a.display_civ for a in cs_actors)
        )

    lines.append("")
    lines.append(
        "Tip: In multiplayer, Civ 6 writes AutoSave_XXXX.Civ6Save every turn, and pressing Quick Save / Ctrl+S "
        "in-game writes a fresh .Civ6Save immediately mid-turn that this tool can inspect right away."
    )
    return "\n".join(lines)
