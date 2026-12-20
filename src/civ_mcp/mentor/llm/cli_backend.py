"""Backends that drive an agent CLI over its stream-json protocol.

Used for subscription quotas that have no plain HTTP API:

- Qoder China edition (``qodercn`` / ``qoderclicn``), protocol taken from the
  official ``qodercn-agent-sdk`` 1.0.20 source: an ``initialize`` control
  request, then one JSON line per user message; text arrives as
  ``stream_event`` / ``content_block_delta`` / ``text_delta`` and the turn
  ends with a ``result`` line. The SDK itself is not used because it pins
  ``mcp`` 1.x, which conflicts with this project.
- Antigravity (``agy``), protocol from its headless documentation:
  ``{"event": "user", ...}`` lines in, ``step_update`` events with
  ``text_delta`` and a final ``result`` out. Not yet verified against a
  real ``agy`` install.

Both run with tools disabled (where the CLI allows it), no session
persistence and an empty working directory, so they act as plain text
models. Each request gets a fresh process.

Start-up is the slow part. Measured on 2026-12-20 with ``qoderclicn`` 1.1.113:
a fresh process needs about 14.6 s before it answers, the model itself about
1 s, and the CLI never replies to the SDK's ``initialize`` request. So nothing
waits for that reply, and once the mentor is running (:meth:`prewarm`) one
spare process is always started ahead of time: a question then gets its first
words about 1 s after it is sent. The process command line carries only a
fixed base prompt; each role's rules travel inside the message, so one spare
serves every role.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import subprocess
import sys
import uuid
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from civ_mcp.mentor.llm.base import (
    BackendError,
    ChatRequest,
    ImageInput,
    flatten_for_cli,
    notify,
)

log = logging.getLogger(__name__)

_STREAM_LIMIT = 16 * 1024 * 1024

BASE_SYSTEM = (
    "你是《文明6》的实时语音导师。每条消息开头的【回答规则】是这次回答必须遵守的规则，"
    "随后的对局数据只包含玩家自己能看到的信息。不要使用任何工具，直接用中文回答。"
)


@dataclass
class CliEvent:
    kind: str  # text | thinking | full_text | done | error | control | ignore
    text: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


class QoderProtocol:
    """Qoder CLI (global ``qodercli`` and China ``qodercn``) stream-json protocol."""

    display = "Qoder"
    include_system_in_prompt = (
        True  # role rules go in the message; see the module docstring
    )

    def __init__(
        self,
        *,
        model: str = "",
        reasoning_effort: str = "",
        thinking: str = "",
        extra_args: list[str] | None = None,
    ):
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.thinking = thinking  # "" = the model's default; "disabled" saves seconds for quick answers
        self.extra_args = list(extra_args or [])
        self._init_id = f"req_1_{uuid.uuid4().hex[:8]}"

    def argv(self, effort: str | None = None) -> list[str]:
        """The command line; ``effort`` (the player's thinking depth) replaces the configured one."""
        thinking, reasoning = self.thinking, self.reasoning_effort
        if effort is not None:
            thinking = "disabled" if effort == "none" else ""
            reasoning = "" if effort in ("", "none") else effort
        args = [
            "-p",
            "--output-format",
            "stream-json",
            "--input-format",
            "stream-json",
            "--include-partial-messages",
            "--tools",
            "",
            "--no-session-persistence",
            "--strict-mcp-config",
            "--system-prompt",
            BASE_SYSTEM,
        ]
        if self.model:
            args += ["--model", self.model]
        if reasoning:
            args += ["--reasoning-effort", reasoning]
        if thinking:
            args += ["--thinking", thinking]
        return args + self.extra_args

    def handshake(self) -> list[dict[str, Any]]:
        # Sent like the official SDK does; qoderclicn 1.1.113 does not answer it,
        # so nothing waits for a reply.
        return [
            {
                "type": "control_request",
                "request_id": self._init_id,
                "request": {
                    "type": "initialize",
                    "subtype": "initialize",
                    "modelPolicyProvider": False,
                },
            }
        ]

    def user_message(self, prompt: str, images: list[ImageInput]) -> dict[str, Any]:
        content: Any = prompt
        if images:
            content = [{"type": "text", "text": prompt}] + [
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": img.mime,
                        "data": img.b64(),
                    },
                }
                for img in images
            ]
        return {
            "type": "user",
            "message": {"role": "user", "content": content},
            "parent_tool_use_id": None,
            "session_id": "default",
        }

    def parse(self, obj: dict[str, Any]) -> CliEvent:
        kind = obj.get("type")
        if kind == "stream_event":
            event = obj.get("event") or {}
            delta = event.get("delta") or {}
            if event.get("type") == "content_block_delta":
                if delta.get("type") == "text_delta":
                    return CliEvent("text", str(delta.get("text") or ""))
                if delta.get("type") == "thinking_delta":  # the model's reasoning
                    return CliEvent("thinking", str(delta.get("thinking") or ""))
            return CliEvent("ignore")
        if kind == "assistant":
            message = obj.get("message") or {}
            blocks = message.get("content") or []
            if isinstance(blocks, str):
                return CliEvent("full_text", blocks)
            text = "".join(
                str(b.get("text") or "")
                for b in blocks
                if isinstance(b, dict) and b.get("type") == "text"
            )
            return CliEvent("full_text", text)
        if kind == "result":
            if obj.get("is_error"):
                reason = (
                    obj.get("error_message")
                    or obj.get("result")
                    or obj.get("subtype")
                    or "error"
                )
                code = obj.get("error_code")
                return CliEvent(
                    "error",
                    f"{reason} (code {code})" if code is not None else str(reason),
                    obj,
                )
            return CliEvent("done", str(obj.get("result") or ""), obj)
        if kind == "control_request":
            return CliEvent("control", raw=obj)
        return CliEvent("ignore")

    def control_reply(self, obj: dict[str, Any]) -> dict[str, Any] | None:
        request_id = obj.get("request_id")
        if not request_id:
            return None
        subtype = (obj.get("request") or {}).get("subtype")
        if subtype == "can_use_tool":
            return {
                "type": "control_response",
                "response": {
                    "subtype": "success",
                    "request_id": request_id,
                    "response": {
                        "behavior": "deny",
                        "message": "Tools are disabled for the mentor.",
                    },
                },
            }
        return {
            "type": "control_response",
            "response": {
                "subtype": "error",
                "request_id": request_id,
                "error": f"Unsupported request: {subtype}",
            },
        }


class AgyProtocol:
    """Antigravity CLI headless stream-json protocol (to be verified on a real install)."""

    display = "agy"
    include_system_in_prompt = True

    def __init__(
        self, *, model: str = "", effort: str = "", extra_args: list[str] | None = None
    ):
        self.model = model
        self.effort = effort
        self.extra_args = list(extra_args or [])

    def argv(self, effort: str | None = None) -> list[str]:
        effort = self.effort if effort is None else effort
        args = ["--output-format", "stream-json", "--input-format", "stream-json"]
        if self.model:
            args += ["--model", self.model]
        if effort:
            args += ["--effort", effort]
        return args + self.extra_args

    def handshake(self) -> list[dict[str, Any]]:
        return []

    def user_message(self, prompt: str, images: list[ImageInput]) -> dict[str, Any]:
        return {"event": "user", "message": {"content": prompt}}

    def parse(self, obj: dict[str, Any]) -> CliEvent:
        kind = obj.get("event") or obj.get("type")
        if kind == "step_update":
            delta = obj.get("text_delta")
            if delta is None and isinstance(obj.get("step"), dict):
                delta = obj["step"].get("text_delta")
            return CliEvent("text", str(delta)) if delta else CliEvent("ignore")
        if kind == "result":
            if obj.get("is_error") or obj.get("error"):
                return CliEvent(
                    "error", str(obj.get("error") or obj.get("result") or "error"), obj
                )
            return CliEvent(
                "done", str(obj.get("result") or obj.get("text") or ""), obj
            )
        if kind == "error":
            return CliEvent(
                "error", str(obj.get("message") or obj.get("error") or obj), obj
            )
        return CliEvent("ignore")

    def control_reply(self, obj: dict[str, Any]) -> dict[str, Any] | None:
        return None


def resolve_cli(cli: str) -> str | None:
    """Full path of a CLI given as a name on PATH or as a path."""
    if not cli:
        return None
    candidate = Path(cli).expanduser()
    if candidate.is_file():
        return str(candidate)
    return shutil.which(cli)


def _is_ide_launcher(path: str) -> bool:
    """``qodercn`` on PATH is usually the Qoder CN IDE's launcher (like VS Code's
    ``code``), which opens the editor instead of answering. It only reaches the
    agent CLI when the IDE has installed its command-line bridge."""
    p = Path(path)
    if p.stem.lower() != "qodercn":
        return False
    bridge = Path.home() / ".qoder-cn" / "entry" / "qodercn.cmd"
    return (p.parent / "code.cmd").exists() and not bridge.is_file()


def resolve_agy_cli(configured: str = "") -> tuple[str | None, str]:
    """Find Antigravity's ``agy`` CLI (it installs to %LOCALAPPDATA%\\agy\\bin, which a
    freshly started program may not have on PATH yet)."""
    names = [configured] if configured else []
    names.append("agy")
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        names.append(str(Path(local) / "agy" / "bin" / "agy.exe"))
    else:
        names.append(str(Path.home() / ".local" / "bin" / "agy"))
    for name in dict.fromkeys(names):
        path = resolve_cli(name)
        if path is not None:
            return path, ""
    return None, "没有找到 agy 命令（安装 Antigravity 后会自动识别）"


def resolve_qoder_cli(
    configured: str, bin_dirs: Path | list[Path] | None = None
) -> tuple[str | None, str]:
    """Find the Qoder CN agent CLI. Returns (path or None, reason when None)."""
    if isinstance(bin_dirs, Path):
        bin_dirs = [bin_dirs]
    names = [configured] if configured else []
    names += [str(d / "qoderclicn.exe") for d in bin_dirs or []]
    names += ["qoderclicn", "qodercn"]
    rejected = ""
    for name in dict.fromkeys(names):
        path = resolve_cli(name)
        if path is None:
            continue
        if _is_ide_launcher(path):
            rejected = f"{path} 是 Qoder CN IDE 的启动器，不是命令行"
            continue
        return path, ""
    reason = "没有找到 Qoder CN 命令行 qoderclicn（在控制面板“组件”页安装，或 civ-mentor tools qoder）"
    return None, f"{reason}；{rejected}" if rejected else reason


class CliSession:
    """One CLI process in stream-json mode."""

    def __init__(
        self,
        exe: str,
        args: list[str],
        protocol: Any,
        *,
        env: dict[str, str],
        cwd: Path,
    ):
        self.exe = exe
        self.args = args
        self.protocol = protocol
        self.env = env
        self.cwd = cwd
        self.proc: asyncio.subprocess.Process | None = None
        self.started_at: float = 0.0
        self.effort: str | None = (
            None  # the effort it was started with; None = the configured one
        )
        self._stderr_tail: deque[str] = deque(maxlen=20)
        self._stderr_task: asyncio.Task | None = None

    async def start(self) -> None:
        """Launch the process and send the handshake; returns without waiting for the CLI."""
        self.cwd.mkdir(parents=True, exist_ok=True)
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        self.proc = await asyncio.create_subprocess_exec(
            self.exe,
            *self.args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self.env,
            cwd=str(self.cwd),
            limit=_STREAM_LIMIT,
            creationflags=creationflags,
        )
        self.started_at = asyncio.get_running_loop().time()
        self._stderr_task = asyncio.create_task(self._drain_stderr())
        for message in self.protocol.handshake():
            await self._write(message)

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    def age(self) -> float:
        return (
            asyncio.get_running_loop().time() - self.started_at
            if self.started_at
            else 0.0
        )

    async def _drain_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        while True:
            line = await self.proc.stderr.readline()
            if not line:
                return
            self._stderr_tail.append(line.decode("utf-8", errors="replace").rstrip())

    def stderr_text(self) -> str:
        return " | ".join(self._stderr_tail)[-800:]

    async def _write(self, obj: dict[str, Any]) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        self.proc.stdin.write(
            (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        )
        await self.proc.stdin.drain()

    async def _read_obj(self) -> dict[str, Any] | None:
        assert self.proc is not None and self.proc.stdout is not None
        while True:
            line = await self.proc.stdout.readline()
            if not line:
                return None
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                log.debug("non-JSON CLI output: %s", text[:200])
                continue
            if isinstance(obj, dict):
                return obj

    async def ask(
        self,
        prompt: str,
        images: list[ImageInput],
        timeout_s: float,
        *,
        first_line_timeout_s: float | None = None,
        on_thinking: Callable[[str], None] | None = None,
    ) -> AsyncIterator[str]:
        try:
            await self._write(self.protocol.user_message(prompt, images))
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            raise BackendError(f"{self.exe}: process is gone ({exc})") from exc
        got_delta = False
        got_line = False
        full_text = ""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise BackendError(f"{self.exe}: timed out after {timeout_s:.0f}s")
            wait = (
                remaining
                if got_line or first_line_timeout_s is None
                else min(remaining, first_line_timeout_s)
            )
            try:
                obj = await asyncio.wait_for(self._read_obj(), timeout=wait)
            except asyncio.TimeoutError as exc:
                if not got_line and first_line_timeout_s is not None:
                    raise BackendError(
                        f"{self.exe}: no output within {wait:.0f}s"
                    ) from exc
                raise BackendError(
                    f"{self.exe}: timed out after {timeout_s:.0f}s"
                ) from exc
            got_line = True
            if obj is None:
                raise BackendError(
                    f"{self.exe} exited: {self.stderr_text() or 'no output'}"
                )
            event = self.protocol.parse(obj)
            if event.kind == "text" and event.text:
                got_delta = True
                yield event.text
            elif event.kind == "thinking" and event.text:
                notify(on_thinking, event.text)
            elif event.kind == "full_text":
                full_text += event.text
            elif event.kind == "done":
                if not got_delta:
                    text = full_text or event.text
                    if text:
                        yield text
                return
            elif event.kind == "error":
                raise BackendError(f"{self.exe}: {event.text}")
            elif event.kind == "control":
                reply = self.protocol.control_reply(obj)
                if reply:
                    await self._write(reply)

    async def close(self) -> None:
        proc = self.proc
        if proc is None:
            return
        self.proc = None
        with contextlib.suppress(Exception):
            if proc.stdin is not None:
                proc.stdin.close()
        if proc.returncode is None:
            await _kill_tree(proc)
        if self._stderr_task is not None:
            self._stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._stderr_task


async def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    if sys.platform == "win32":
        # .cmd shims start a child node/bun process; kill the whole tree.
        with contextlib.suppress(Exception):
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/PID",
                str(proc.pid),
                "/T",
                "/F",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            await asyncio.wait_for(killer.wait(), timeout=5)
    with contextlib.suppress(ProcessLookupError, Exception):
        proc.kill()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=5)


SPARE_MAX_AGE_S = (
    900.0  # an idle spare is replaced after 15 minutes, so it never goes stale
)
SPARE_CHECK_S = 30.0
SPARE_FIRST_LINE_S = (
    20.0  # a ready spare prints its first line within ~1 s of a question
)
COLD_START_S = (
    15.0  # qoderclicn takes ~14.6 s from launch to its first answer (measured)
)


class StreamJsonCliBackend:
    def __init__(
        self,
        provider: str,
        cli: str,
        protocol: Any,
        *,
        model: str = "",
        env: dict[str, str] | None = None,
        workdir: Path,
        keep_warm: bool = True,
        spare_max_age_s: float = SPARE_MAX_AGE_S,
        spare_check_s: float = SPARE_CHECK_S,
    ):
        self.provider = provider
        self.cli = cli
        self.protocol = protocol
        self.model = model or "default"
        self.name = (
            f"{provider}:{model}" if model else provider
        )  # no model: the CLI's own default (Qoder: Auto)
        self.effort = ""  # for display; the effort itself is in the protocol's argv
        self.env = {**os.environ, **(env or {})}
        self.workdir = workdir
        self.keep_warm = keep_warm
        self.spare_max_age_s = spare_max_age_s
        self.spare_check_s = spare_check_s
        self._warm = (
            False  # set by prewarm(): the mentor is running, keep a spare ready
        )
        self._closing = False
        # Warm processes by command line: the effort is part of it, so a process
        # only answers questions asked with the effort it was started with.
        self._spares: dict[tuple[str, ...], CliSession] = {}
        # Which effort each role asks with (None = the configured one). Roles that
        # share this backend but ask with different efforts get a spare each.
        self._wanted: dict[str, str | None] = {}
        self._keeper: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()
        self._lock = asyncio.Lock()

    @property
    def display(self) -> str:
        return getattr(self.protocol, "display", "") or self.provider

    def executable(self) -> str:
        exe = resolve_cli(self.cli)
        if exe is None:
            raise BackendError(f"{self.provider}: command {self.cli!r} not found")
        return exe

    def _argv(self, effort: str | None) -> list[str]:
        """The command line for one effort; None = the configured one."""
        return self.protocol.argv() if effort is None else self.protocol.argv(effort)

    def _key(self, effort: str | None) -> tuple[str, ...]:
        return tuple(self._argv(effort))

    def spare_for(self, effort: str | None = None) -> CliSession | None:
        """The warm process waiting for a question asked with ``effort``, if any."""
        return self._spares.get(self._key(effort))

    def _wanted_keys(self) -> dict[tuple[str, ...], str | None]:
        """The command lines to keep a spare for, each with an effort that gives it."""
        out: dict[tuple[str, ...], str | None] = {}
        for effort in list(self._wanted.values()) or [None]:
            out.setdefault(self._key(effort), effort)
        return out

    def prefer_effort(self, effort: str | None, role: str = "") -> None:
        """The effort ``role`` asks with from now on (the player's thinking depth).

        The spare for the old effort is closed and one for the new effort
        started, unless another role sharing this backend still asks with it.
        """
        if role in self._wanted and self._wanted[role] == effort:
            return
        self._wanted[role] = effort
        self._schedule_refill()

    async def _start_session(self, effort: str | None = None) -> CliSession:
        session = CliSession(
            self.executable(),
            self._argv(effort),
            self.protocol,
            env=self.env,
            cwd=self.workdir,
        )
        session.effort = effort
        try:
            await session.start()
        except BaseException:
            await session.close()
            raise
        return session

    async def _take_session(
        self, effort: str | None = None
    ) -> tuple[CliSession, CliSession | None]:
        """A process for one request, and the warm spare it is (None: just started)."""
        spare = self._spares.pop(self._key(effort), None)
        if spare is not None:
            if spare.alive:
                return spare, spare
            await spare.close()
        return await self._start_session(effort), None

    def _wants_spare(self) -> bool:
        return self.keep_warm and self._warm and not self._closing

    async def _refill(self) -> None:
        """Start the missing spares and close those no role asks for any more."""
        async with self._lock:
            if not self._wants_spare():
                return
            wanted = self._wanted_keys()
            for key in [k for k in self._spares if k not in wanted]:
                await self._spares.pop(key).close()
            for key, effort in wanted.items():
                if key in self._spares or not self._wants_spare():
                    continue
                try:
                    self._spares[key] = await self._start_session(effort)
                except Exception as exc:
                    log.info("%s: could not start a spare process: %s", self.name, exc)

    def _schedule_refill(self) -> None:
        if self._wants_spare():
            task = asyncio.ensure_future(self._refill())
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _keep(self) -> None:
        """Keep the spare processes ready and replace each before it gets old."""
        while not self._closing:
            for key, old in list(self._spares.items()):
                if not old.alive:
                    if self._spares.get(key) is old:
                        del self._spares[key]
                    await old.close()
                elif old.age() > self.spare_max_age_s:
                    fresh = None
                    try:
                        fresh = await self._start_session(old.effort)
                    except Exception as exc:
                        log.info(
                            "%s: could not refresh the spare process: %s",
                            self.name,
                            exc,
                        )
                    if fresh is not None:
                        if self._spares.get(key) is old and not self._closing:
                            self._spares[key] = (
                                fresh  # the old one stayed usable until now
                            )
                            await old.close()
                        else:  # a question took the old one meanwhile, or we are shutting down
                            await fresh.close()
            await self._refill()
            await asyncio.sleep(self.spare_check_s)

    def _starting_note(self, spare: CliSession | None) -> str:
        """What the player waits for before the model even sees the question."""
        if spare is None:
            return f"正在启动 {self.display}（通常约 {COLD_START_S:.0f} 秒）"
        age = spare.age()
        if age < COLD_START_S:
            return f"{self.display} 还在启动（已 {age:.0f} 秒，通常约 {COLD_START_S:.0f} 秒）"
        return ""

    async def stream(self, req: ChatRequest) -> AsyncIterator[str]:
        prompt = flatten_for_cli(
            req, include_system=self.protocol.include_system_in_prompt
        )
        images = (
            [img for m in req.messages if m.role == "user" for img in m.images]
            if isinstance(self.protocol, QoderProtocol)
            else []
        )
        effort = req.effort_override
        session, spare = await self._take_session(effort)
        self._schedule_refill()
        note = self._starting_note(spare)
        if note:
            notify(req.on_status, note)
        produced = False
        try:
            if spare is not None:
                try:
                    async for text in session.ask(
                        prompt,
                        images,
                        req.timeout_s,
                        first_line_timeout_s=SPARE_FIRST_LINE_S,
                        on_thinking=req.on_reasoning,
                    ):
                        produced = True
                        yield text
                    return
                except BackendError as exc:
                    if produced:
                        raise
                    log.info(
                        "%s: the spare process failed (%s); asking a fresh one",
                        self.name,
                        exc,
                    )
                await session.close()
                notify(req.on_status, self._starting_note(None))
                session = await self._start_session(effort)
            async for text in session.ask(
                prompt, images, req.timeout_s, on_thinking=req.on_reasoning
            ):
                yield text
        finally:
            await session.close()

    async def prewarm(self) -> None:
        """Called once the mentor is running: from now on keep a spare process ready."""
        if not self.keep_warm or self._closing:
            return
        self._warm = True
        if self._keeper is None or self._keeper.done():
            self._keeper = asyncio.ensure_future(self._keep())

    async def aclose(self) -> None:
        self._closing = True
        self._warm = False
        tasks = [t for t in [self._keeper, *self._tasks] if t is not None]
        self._keeper = None
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(BaseException):
                await task
        spares, self._spares = list(self._spares.values()), {}
        for spare in spares:
            await spare.close()
