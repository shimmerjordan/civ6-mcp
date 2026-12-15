"""Offload heavy Civ 6 strategic analysis to the official Gemini CLI (``gemini -p``).

Uses the user's independent Gemini CLI OAuth quota rather than consuming ``agy``
quota, while reusing ``civ6-mcp``'s in-process fused advisor briefing (CSV turn
logs + decompressed ``.Civ6Save`` cities + tech/civic/policy trees + ``Lua.log``).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import shutil
import subprocess
import sys

from civ_mcp.sources.advisor import build_advisor_briefing
from civ_mcp.sources.logs import format_log_telemetry

_VALID_EXTRA_CATEGORIES = {
    "stats",
    "trends",
    "scores",
    "players",
    "builds",
    "research",
    "units",
    "envoys",
    "empire_extra",
    "combat",
    "diplomacy",
    "deals",
    "trade",
    "boosts",
    "great_people",
    "governors",
    "world_congress",
}


def find_gemini_cli() -> str | None:
    """Locate the official ``@google/gemini-cli`` executable on PATH or standard npm prefix."""
    found = shutil.which("gemini")
    if found:
        return found
    if sys.platform == "win32":
        appdata = Path.home() / "AppData" / "Roaming" / "npm"
        for name in ("gemini.cmd", "gemini.CMD", "gemini.exe"):
            cand = appdata / name
            if cand.exists():
                return str(cand)
    else:
        for cand in (
            Path.home() / ".npm-global" / "bin" / "gemini",
            Path("/usr/local/bin/gemini"),
        ):
            if cand.exists():
                return str(cand)
    return None


def build_gemini_headless_cmd(
    prompt: str,
    *,
    gemini_bin: str | None = None,
    model: str | None = None,
    allow_mcp: bool = False,
    mcp_server_name: str = "civ6",
) -> list[str]:
    """Construct the ``gemini -p ...`` CLI invocation for headless delegation."""
    exe = gemini_bin or find_gemini_cli() or "gemini"
    cmd = [exe, "-p", prompt, "--output-format", "text", "--skip-trust"]
    if model and model.strip():
        cmd.extend(["--model", model.strip()])
    if allow_mcp:
        cmd.extend(["--yolo", "--allowed-mcp-server-names", mcp_server_name])
    else:
        # Disable MCP server startup inside nested headless call to avoid spawning
        # a recursive civ-mcp process and keep latency minimal.
        cmd.extend(["--allowed-mcp-server-names", "__none__"])
    return cmd


async def delegate_analysis_to_gemini_cli(
    prompt: str,
    *,
    include_briefing: bool = True,
    categories: list[str] | None = None,
    model: str | None = None,
    player: str | None = None,
    scope: str | None = None,
    match_id: str | None = None,
    turn: int | None = None,
    allow_mcp: bool = False,
    timeout_seconds: int = 120,
    logs_dir: Path | None = None,
    saves_dir: Path | None = None,
    data_dir: Path | None = None,
) -> str:
    """Run a heavy strategic analysis prompt on Gemini CLI's independent OAuth quota."""
    q = (prompt or "").strip()
    if not q:
        return "Error: prompt cannot be empty."

    gemini_bin = find_gemini_cli()
    if not gemini_bin:
        return (
            "Gemini CLI (`gemini`) is not installed on this machine.\n"
            "Install it with: `npm install -g @google/gemini-cli` and run `gemini` once to complete Google OAuth sign-in."
        )

    context_blocks: list[str] = []
    if include_briefing:
        brief = await build_advisor_briefing(
            player=player,
            scope=scope,
            match_id=match_id,
            turn=turn,
            logs_dir=logs_dir,
            saves_dir=saves_dir,
            data_dir=data_dir,
            skip_tuner=True,
        )
        context_blocks.append(brief)

    for raw_cat in categories or []:
        cat = raw_cat.strip().lower()
        if cat in _VALID_EXTRA_CATEGORIES:
            block = await asyncio.to_thread(
                format_log_telemetry,
                category=cat,
                logs_dir=logs_dir,
                match_id=match_id,
                turn=turn,
                data_dir=data_dir,
                player=player,
                scope=scope,
            )
            context_blocks.append(block)

    stdin_payload = "\n\n---\n\n".join(context_blocks) if context_blocks else None
    full_prompt = (
        "You are a Civilization VI Multiplayer Strategic Advisor. "
        "Use the structured Civ 6 game telemetry provided on stdin to answer the user's request thoroughly, "
        "with concrete turn-by-turn recommendations grounded strictly in the provided data.\n\n"
        f"User Request:\n{q}"
        if stdin_payload
        else q
    )

    cmd = build_gemini_headless_cmd(
        full_prompt,
        gemini_bin=gemini_bin,
        model=model,
        allow_mcp=allow_mcp,
    )

    kwargs: dict[str, object] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    def _run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            cmd,
            input=stdin_payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(15, min(timeout_seconds, 300)),
            **kwargs,  # type: ignore[arg-type]
        )

    try:
        proc = await asyncio.to_thread(_run)
    except subprocess.TimeoutExpired:
        return f"Gemini CLI timed out after {timeout_seconds}s. Try a narrower question or faster model (e.g. model='gemini-3.5-flash')."
    except OSError as exc:
        return f"Failed to launch Gemini CLI ({gemini_bin}): {exc}"

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()

    if proc.returncode != 0:
        combined = f"{stderr}\n{stdout}".strip()
        if "Please set an Auth method" in combined or proc.returncode == 41:
            return (
                "Gemini CLI 尚未完成 Google 登录认证，无法调用 Gemini CLI 额度。\n"
                "请在 Civ 6 Advisor GUI 顶部点击「✨ 切换到 Gemini / 启动 Gemini」（或在终端运行 `gemini`）完成一次官方 Google OAuth 登录，完成后即可直接使用独立额度。"
            )
        return f"Gemini CLI exited with code {proc.returncode}:\n{combined[:1500]}"

    model_tag = f" ({model})" if model else ""
    header = f"[Delegated to Gemini CLI{model_tag} — independent Gemini CLI OAuth quota]\n\n"
    return header + (stdout or "(Gemini CLI returned empty output)")
