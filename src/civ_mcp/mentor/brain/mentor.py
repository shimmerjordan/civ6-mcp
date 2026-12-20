"""The mentor: push-to-talk question -> speech recognition -> model -> speech.

Everything runs on one asyncio loop. The hotkey poller and the audio
callbacks live on their own threads and hand over through
``loop.call_soon_threadsafe``; file reads and screenshots go to worker
threads. Pressing the talk key while the mentor thinks or speaks stops it
and cancels the answer in flight (barge-in); the interrupted question stays
in the conversation memory, so the next question can build on it.

The messages to the model keep what changes least first (the slow game
sections, the conversation) and what changes all the time last (the live
game data, the question), so providers can reuse their work on the start of
the prompt (prompt caching).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from civ_mcp.mentor import trace as tr
from civ_mcp.mentor.audio.mic import SAMPLE_RATE as MIC_RATE
from civ_mcp.mentor.audio.mic import db, duration_ms, mic_test_verdict
from civ_mcp.mentor.brain.memory import ConversationMemory
from civ_mcp.mentor.brain.prompts import (
    DEPTHS,
    depth_of,
    is_nothing,
    parse_depth_command,
    system_prompt,
    wants_screenshot,
    wants_strategist,
)
from civ_mcp.mentor.brain.steps import StepTrail, TypicalTimes
from civ_mcp.mentor.config import MentorConfig
from civ_mcp.mentor.game.briefing import BriefingBuilder, GameContext
from civ_mcp.mentor.game.store import GameStore, LogFeeds, StoreEvent
from civ_mcp.mentor.llm.base import ChatMessage, ImageInput
from civ_mcp.mentor.tts.chunker import SentenceChunker, clean_for_speech

log = logging.getLogger(__name__)

MEMORY_FILE = (
    "memory.json"  # in the data folder: the conversation, kept across restarts
)
TIMINGS_FILE = "timings.json"  # how long each model usually takes
ACK_PHRASE = "好，我仔细想想。"  # said while deep analysis thinks (not at depth "fast")
TICK_S = 1.0  # how often the waiting seconds in the caption move on
TURN_BRIEFING_DELAY_S = 4.0  # the mod refreshes its queries right after a turn begins
WINDOW_CHECK_S = 5.0
DEVICE_CHECK_S = 2.0  # how often Windows' default microphone and speaker are checked
VOICE_POLL_S = 0.03  # while the key is held: how often to look whether a voice started
MIC_TEST_TICK_S = 0.1  # microphone test: how often the level goes to the panel
# The in-game panel's 请导师分析本回合: the mod re-reads its queries right
# after the request; the answer waits for these sections (at most this long).
ANALYSIS_SECTIONS = ("overview", "notifications", "cities", "units")
ANALYSIS_WAIT_S = 6.0
ANALYSIS_POLL_S = 0.2
CONTEXT_STEPS = {  # the answer's "read the game" step, by where the data came from
    "mod_stale": "Mod 旧数据",
    "legacy": "旧版 Mod 数据",
    "external": "日志与存档",
    "none": "没有对局数据",
}


@dataclass
class MentorParts:
    stt: Any = None
    tts: Any = None
    fast: Any = None
    strategist: Any = None
    briefing: Any = None  # turn reminders; None = use the fast router
    player: Any = None
    mic: Any = None
    devices: Any = (
        None  # app.AudioDevices: opens mic and player, follows Windows' defaults
    )
    notes: list[str] = field(
        default_factory=list
    )  # what could not be set up, for the console


class _NullHud:
    def show(self, state: str, text: str = "") -> None:
        pass

    def suspend(self, hidden: bool) -> None:
        pass

    def speaking(self, on: bool) -> None:
        pass

    def close(self) -> None:
        pass


class Mentor:
    def __init__(
        self,
        cfg: MentorConfig,
        parts: MentorParts,
        *,
        store: GameStore,
        briefing: BriefingBuilder,
        feeds: LogFeeds | None = None,
        hud: Any = None,
        trace_log: tr.TraceLog | None = None,
        capture_fn: Callable[..., Any] | None = None,
        window_fn: Callable[[], Any] | None = None,
        console: Callable[[str], None] | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        memory_path: Path | None = None,
        timings_path: Path | None = None,
    ):
        self.cfg = cfg
        self.parts = parts
        self.store = store
        self.briefing = briefing
        self.feeds = feeds
        self.hud = hud or _NullHud()
        self.trace_log = trace_log
        self.capture_fn = capture_fn
        self.window_fn = window_fn
        self.console = console or (lambda text: None)
        # Structured events for the control panel: question, step (what the answer
        # being prepared is doing), answer_partial, answer_done, answer_cancelled, say,
        # error, listening (key down), hearing (a voice started), recognizing (key up),
        # idle, devices, mic_test / mic_level / mic_test_done (microphone test),
        # depth (the thinking depth changed).
        self._on_event = on_event
        # The conversation: recent exchanges word for word, older ones summarised,
        # interrupted ones kept (saved in the data folder when a path is given).
        self.conversation = ConversationMemory(memory_path)
        self.depth = cfg.coach.depth if cfg.coach.depth in DEPTHS else "normal"
        self._timings = TypicalTimes(timings_path)
        self._phrases: dict[str, bytes] = {}  # fixed phrases, synthesised once
        self.window_mode = "unknown"
        self._loop: asyncio.AbstractEventLoop | None = None
        self._answer_task: asyncio.Task | None = None
        self._analysis: asyncio.Task | None = None  # answering the in-game panel
        self._trail: StepTrail | None = None  # the steps of the answer in progress
        self._recording: tr.UtteranceTrace | None = None
        self._recording_mic: Any = (
            None  # the microphone that records, even if it is replaced
        )
        self._mic_test: asyncio.Task | None = None
        self._mic_test_mic: Any = None  # the microphone the test records with
        self._live = False
        self._briefed_turns: set[int] = set()
        self._proactive: dict[int, int] = {}
        self._stopping = asyncio.Event()
        self._background: set[asyncio.Task] = set()

    def emit(self, event: str, /, **data: Any) -> None:
        if self._on_event is not None:
            try:
                self._on_event(event, data)
            except Exception:  # a broken listener must never stop the mentor
                log.debug("event listener failed", exc_info=True)

    # ------------------------------------------------------------------
    # Push-to-talk (called on the loop thread)
    # ------------------------------------------------------------------

    def ptt_down(self) -> None:
        """Key down: record. The caption says "请说话" until a voice is heard (:meth:`_watch_voice`)."""
        if self._recording is not None:  # the panel's button and the key both held
            return
        # Thinking or speaking stops at once; the question stays remembered.
        interrupted = self.interrupt()
        self._stop_mic_test("按了说话键，测试已取消")
        self._prewarm_routers()  # the question goes out a few seconds from now
        mic = self.parts.mic
        if mic is None:
            devices = self.parts.devices
            reason = devices.errors.get("input", "") if devices is not None else ""
            self.hud.show("error", "没有可用的麦克风")
            self.emit(
                "error",
                text="没有可用的麦克风" + (f"：{reason}" if reason else ""),
            )
            return
        trace = tr.UtteranceTrace("question")
        trace.mark(tr.KEY_DOWN)
        mic.begin_segment()
        self._recording = trace
        self._recording_mic = mic
        self.hud.show("listening", "已打断，请说话……" if interrupted else "请说话……")
        self.emit("listening", interrupted=interrupted)
        self._spawn(self._watch_voice(mic, trace))

    async def _watch_voice(self, mic: Any, trace: tr.UtteranceTrace) -> None:
        """While the key is held: switch to "hearing" once the microphone picks up a voice."""
        while self._recording is trace:
            if getattr(mic, "voiced", False):
                self.hud.show("hearing", "正在听你说……")
                self.emit("hearing")
                return
            await asyncio.sleep(VOICE_POLL_S)

    def ptt_up(self) -> None:
        trace, self._recording = self._recording, None
        mic, self._recording_mic = self._recording_mic, None
        if trace is None or mic is None:
            return
        pcm = mic.end_segment()
        trace.mark(tr.KEY_UP)
        if duration_ms(pcm, MIC_RATE) < self.cfg.audio.min_utterance_ms:
            self.hud.show("idle", "")
            self.emit("idle", reason="too_short")
            return
        if getattr(mic, "silent", False):
            # Nothing but silence: a muted or wrong microphone. Recognising it
            # would only cost time (cloud recognisers even invent words).
            self.hud.show("idle", "（没听到声音）")
            self.emit("idle", reason="no_voice")
            return
        voiced = bool(getattr(mic, "voiced", True))
        self.emit(
            "recognizing",
            seconds=round(duration_ms(pcm, MIC_RATE) / 1000, 1),
            voiced=voiced,
        )
        # Listening is over the moment the key comes up: the caption switches to
        # "thinking" now, not when recognition is done.
        trail = self._new_trail()
        trail.set("stt", "识别语音")
        self._answer_task = self._spawn(
            self.handle_utterance(pcm, trace, voiced=voiced, trail=trail)
        )

    def ask(self, text: str, *, speak: bool = True) -> None:
        """A typed question (from the control panel); replaces any answer in progress."""
        text = text.strip()
        if not text:
            return
        self.interrupt()
        self._answer_task = self._spawn(self.answer(text, speak=speak))

    def briefing_now(self) -> None:
        """Turn reminder on request, even if this turn already had one."""
        self._spawn(self.turn_briefing(self.store.turn, force=True))

    def request_analysis(
        self, turn: int | None = None, *, since: float | None = None
    ) -> None:
        """The in-game panel's 请导师分析本回合: answer as if the player had asked.

        ``since`` is when the request arrived: the mod re-reads its queries
        right after it, and the answer waits briefly for those fresh sections.
        Ignored while the talk key is held or the microphone is tested, and
        while an earlier request is still being answered.
        """
        if self._recording is not None or self._mic_test is not None:
            return
        if self._analysis is not None and not self._analysis.done():
            return
        self.interrupt()
        if not isinstance(turn, int) or turn < 0:
            turn = self.store.turn
        where = f"第 {turn} 回合" if turn is not None else "现在"
        question = f"分析一下{where}的局势：这回合我该先做什么？"
        context = self._spawn(self._fresh_context(since))
        self._analysis = self._answer_task = self._spawn(
            self.answer(question, source="game", context=context)
        )

    async def _fresh_context(self, since: float | None) -> GameContext:
        """The game data, once the mod has re-read the main sections after ``since``."""
        if since is not None and self.store.observer_alive():
            loop = asyncio.get_running_loop()
            deadline = loop.time() + ANALYSIS_WAIT_S
            while not self._sections_fresh(since) and loop.time() < deadline:
                await asyncio.sleep(ANALYSIS_POLL_S)
        return await self._read_context()

    def _sections_fresh(self, since: float) -> bool:
        sections = self.store.sections
        return all(
            name in sections and sections[name].updated_at >= since
            for name in ANALYSIS_SECTIONS
        )

    def interrupt(self) -> bool:
        """Stop talking now and drop the answer being prepared.

        True when there was something to stop. The interrupted question (and
        what was said of its answer) stays in the conversation memory.
        """
        stopped = False
        if self._answer_task is not None and not self._answer_task.done():
            self._answer_task.cancel()
            stopped = True
        self._answer_task = None
        if self._trail is not None:
            self._trail.close()
        self._trail = None  # a cancelled answer reports no more steps
        player = self.parts.player
        if player is not None:
            stopped = stopped or bool(getattr(player, "busy", False))
            player.stop()
        return stopped

    # ------------------------------------------------------------------
    # Thinking depth
    # ------------------------------------------------------------------

    def _apply_depth(self) -> None:
        """Deep-analysis models start their spare process with the depth's effort."""
        router = self.parts.strategist
        prefer = getattr(router, "prefer_effort", None)
        if prefer is not None:
            try:
                prefer(depth_of(self.depth).effort)
            except Exception:
                log.debug("prefer_effort failed", exc_info=True)

    def set_depth(self, level: str, *, source: str = "panel") -> bool:
        """How hard deep analysis thinks from now on: fast | normal | deep | custom.

        ``source`` is where the change came from: panel, voice or game (the
        in-game panel's buttons). Voice and game changes are confirmed aloud,
        since the in-game panel cannot show the mentor's reply.
        """
        if level not in DEPTHS:
            self.emit("error", text=f"未知的思考深度：{level}")
            return False
        changed = level != self.depth
        self.depth = level
        self.cfg.coach.depth = level
        if changed:
            self._apply_depth()
        d = depth_of(level)
        self.emit("depth", level=level, label=d.label, source=source, changed=changed)
        self.console(f"思考深度：{d.label}（{d.blurb}）")
        if source in ("voice", "game"):
            if changed:
                text = f"好，思考深度调成{d.label}。{d.blurb}。"
            else:
                text = f"思考深度已经是{d.label}。"
            self._spawn(self.say(text, kind="depth"))
        return True

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    def _prewarm_routers(self) -> None:
        """Open the models' connections again (idle HTTP connections close after seconds)."""
        for router in (self.parts.fast, self.parts.strategist):
            if router is not None and hasattr(router, "prewarm"):
                self._spawn(router.prewarm())

    # ------------------------------------------------------------------
    # Steps of the answer being prepared
    # ------------------------------------------------------------------

    def _new_trail(self) -> StepTrail:
        if self._trail is not None:
            self._trail.close()
        trail = StepTrail(self._trail_changed)
        self._trail = trail
        self._spawn(self._tick(trail))
        return trail

    async def _tick(self, trail: StepTrail) -> None:
        """While the player waits, the seconds in the caption and the panel move on."""
        while not trail.closed and trail is self._trail and not trail.answering:
            await asyncio.sleep(TICK_S)
            trail.tick()

    def _end_trail(self, trail: StepTrail) -> None:
        trail.close()
        if self._trail is trail:
            self._trail = None

    def _trail_changed(self, trail: StepTrail) -> None:
        if trail is not self._trail:  # an answer that was replaced or cancelled
            return
        self.emit(
            "step",
            steps=trail.to_list(),
            gist=trail.gist,
            note=trail.note,
            hint=trail.hint(),
        )
        if not trail.answering:  # once words arrive, the caption shows them instead
            self.hud.show("thinking", trail.caption())

    def _context_step(self, trail: StepTrail, ctx: GameContext) -> None:
        if ctx.source == "mod":
            turn = self.store.turn
            text = f"第 {turn} 回合局势" if turn is not None else "已读局势"
        else:
            text = CONTEXT_STEPS.get(ctx.source, "已读局势")
        trail.set(
            "context",
            text,
            "skip" if ctx.source == "none" else "done",
            detail=f"数据来源：{ctx.label}",
        )

    def _hud_speaking(self, on: bool) -> None:
        speaking = getattr(self.hud, "speaking", None)
        if speaking is not None:
            try:
                speaking(on)
            except Exception:
                log.debug("hud.speaking failed", exc_info=True)

    # ------------------------------------------------------------------
    # Microphone test (the panel's 测试麦克风 while the mentor runs)
    # ------------------------------------------------------------------

    def start_mic_test(self, seconds: float = 4.0) -> None:
        """Record from the mentor's own microphone and recognise it locally.

        Live levels go out as ``mic_level`` events and the outcome as
        ``mic_test_done``. Only local recognisers are used: the test
        recording never leaves this PC. Pressing the talk key cancels it.
        """
        if self._recording is not None or self._mic_test is not None:
            self.emit("mic_test_done", ok=False, error="正在录音，稍后再试")
            return
        mic = self.parts.mic
        if mic is None:
            devices = self.parts.devices
            reason = devices.errors.get("input", "") if devices is not None else ""
            self.emit(
                "mic_test_done",
                ok=False,
                error="没有可用的麦克风" + (f"：{reason}" if reason else ""),
            )
            return
        self.interrupt()
        seconds = max(1.0, min(8.0, float(seconds)))
        mic.begin_segment()
        self._mic_test_mic = mic
        self._mic_test = self._spawn(self._run_mic_test(mic, seconds))

    def _stop_mic_test(self, reason: str) -> None:
        task, self._mic_test = self._mic_test, None
        mic, self._mic_test_mic = self._mic_test_mic, None
        if task is None:
            return
        task.cancel()
        if mic is not None:
            mic.end_segment()  # drop the test recording
        self.emit("mic_test_done", ok=False, cancelled=True, error=reason)

    def _input_name(self) -> str:
        devices = self.parts.devices
        if devices is None:
            return ""
        try:
            return str(
                devices.describe(self.parts.mic, self.parts.player).get("input") or ""
            )
        except Exception:
            return ""

    async def _run_mic_test(self, mic: Any, seconds: float) -> None:
        loop = asyncio.get_running_loop()
        threshold = getattr(mic, "threshold", 0.0)
        noise = getattr(mic, "noise_floor", 0.0)
        device = self._input_name()
        self.emit(
            "mic_test",
            phase="recording",
            seconds=seconds,
            device=device,
            threshold_db=db(threshold),
            noise_db=db(noise),
        )
        end = loop.time() + seconds
        while (left := end - loop.time()) > 0:
            self.emit(
                "mic_level",
                db=db(getattr(mic, "level", 0.0)),
                voiced=bool(getattr(mic, "voiced", False)),
                left=round(left, 1),
            )
            await asyncio.sleep(min(MIC_TEST_TICK_S, left))
        if self._mic_test_mic is not mic:  # cancelled meanwhile
            return
        self._mic_test_mic = None
        pcm = mic.end_segment()
        result: dict[str, Any] = {
            "ok": True,
            "source": "engine",
            "device": device,
            "seconds": round(duration_ms(pcm, MIC_RATE) / 1000, 1),
            "peak_db": db(getattr(mic, "peak", 0.0)),
            "noise_db": db(noise),
            "threshold_db": db(threshold),
            "voiced": bool(getattr(mic, "voiced", False)),
            "silent": bool(getattr(mic, "silent", False)),
            "text": None,
            "stt": "",
        }
        engines = [
            e
            for e in getattr(self.parts.stt, "engines", [self.parts.stt])
            if e is not None and getattr(e, "local", False)
        ]
        if engines and not result["silent"]:
            self.emit("mic_test", phase="recognizing")
            try:
                result["text"] = (await engines[0].transcribe(pcm, MIC_RATE)).strip()
                result["stt"] = getattr(engines[0], "name", "")
            except Exception as exc:
                log.warning("microphone test: recognition failed: %s", exc)
                result["stt_error"] = str(exc)[:200]
        result.update(mic_test_verdict(result))
        if self._mic_test is asyncio.current_task():
            self._mic_test = None
        self.emit("mic_test_done", **result)

    # ------------------------------------------------------------------
    # Answering
    # ------------------------------------------------------------------

    async def handle_utterance(
        self,
        pcm: bytes,
        trace: tr.UtteranceTrace,
        *,
        voiced: bool = True,
        trail: StepTrail | None = None,
    ) -> None:
        """Recognise a recording and answer it. ``voiced``: the level detector heard a voice."""
        trail = trail or self._new_trail()
        if self.parts.stt is None:
            self._end_trail(trail)
            self.hud.show("error", "没有可用的语音识别（运行 civ-mentor doctor 查看）")
            self.emit("error", text="没有可用的语音识别（在“组件”页下载本地识别模型）")
            return
        # The game data is read while the speech is recognised, not after.
        context = self._spawn(self._read_context())
        started = asyncio.get_running_loop().time()
        try:
            text = (await self.parts.stt.transcribe(pcm, MIC_RATE)).strip()
        except asyncio.CancelledError:
            context.cancel()
            self._end_trail(trail)
            raise
        except Exception as exc:
            context.cancel()
            self._end_trail(trail)
            log.warning("speech recognition failed: %s", exc)
            self.hud.show("error", "语音识别失败")
            self.emit("error", text=f"语音识别失败：{exc}")
            return
        trace.mark(tr.STT_DONE)
        trace.meta["stt"] = getattr(self.parts.stt, "last_engine", None) or getattr(
            self.parts.stt, "name", ""
        )
        if not text:
            context.cancel()
            self._end_trail(trail)
            self.hud.show("idle", "（没听清）" if voiced else "（没听到声音）")
            self.emit("idle", reason="nothing_heard" if voiced else "no_voice")
            return
        seconds = asyncio.get_running_loop().time() - started
        trail.set("stt", f"识别 {seconds:.1f} 秒", "done")
        await self.answer(text, trace, source="voice", trail=trail, context=context)

    async def _read_context(self) -> GameContext:
        return await self.briefing.build_context(
            max_chars=self.cfg.coach.briefing_max_chars
        )

    def _pick_router(self, text: str) -> tuple[str, Any]:
        fast, deep = self.parts.fast, self.parts.strategist
        usable = lambda r: r is not None and bool(getattr(r, "backends", None))  # noqa: E731
        if wants_strategist(text) and usable(deep):
            return "strategist", deep
        if usable(fast):
            return "fast", fast
        if usable(deep):
            return "strategist", deep
        return "fast", fast

    async def _screenshot(self) -> tuple[ImageInput | None, str]:
        if self.capture_fn is None:
            return None, ""
        v = self.cfg.vision
        try:
            shot, reason = await asyncio.to_thread(
                self.capture_fn,
                max_edge=v.max_edge,
                jpeg_quality=v.jpeg_quality,
                mark_cursor=v.mark_cursor,
            )
        except Exception as exc:
            log.debug("screenshot failed: %s", exc)
            return None, "截图失败"
        if shot is None:
            return None, reason
        return ImageInput(shot.data, shot.mime, v.detail), ""

    async def answer(
        self,
        text: str,
        trace: tr.UtteranceTrace | None = None,
        *,
        speak: bool = True,
        force_image: bool | None = None,
        on_text: Callable[[str], None] | None = None,
        source: str = "text",
        trail: StepTrail | None = None,
        context: asyncio.Future | None = None,
    ) -> str:
        """Answer ``text``. ``context``: the game data, already being read (voice questions).

        "思考深度调到快" and the like change the setting instead of asking a model.
        """
        level = parse_depth_command(text)
        if level is not None:
            if context is not None:
                context.cancel()
            if trail is not None:
                self._end_trail(trail)
            self.console(f"你：{text}")
            self.set_depth(level, source="voice" if source == "voice" else "text")
            return ""
        trace = trace or tr.UtteranceTrace("question")
        if trail is None or trail is not self._trail:
            trail = self._new_trail()
        role, router = self._pick_router(text)
        trace.meta["role"] = role
        self.console(f"你：{text}")
        trail.question = text
        self.hud.show("thinking", trail.caption())
        self.emit(
            "question",
            text=text,
            role=role,
            source=source,
            steps=trail.to_list(),
            depth=self.depth,
        )
        if router is None or not getattr(router, "backends", None):
            if context is not None:
                context.cancel()
            trail.set("model", "没有可用的模型", "fail")
            self._end_trail(trail)
            msg = "没有可用的模型（检查 API key 或命令行工具，运行 civ-mentor doctor）"
            self.hud.show("error", msg)
            self.emit(
                "error",
                text="没有可用的模型：在“设置”里填 OpenAI key，或在“组件”页安装并登录 Qoder",
            )
            return ""
        started = asyncio.get_running_loop().time()
        turn = self.store.turn
        said = [""]  # the answer so far: remembered with the question if interrupted
        depth = depth_of(self.depth)
        ack_task = None
        try:
            if (
                role == "strategist"
                and speak
                and self.parts.tts is not None
                and depth.key != "fast"
            ):
                ack_task = asyncio.ensure_future(self._phrase(ACK_PHRASE))
            trail.set("context", "读局势")
            ctx = await (context if context is not None else self._read_context())
            self._context_step(trail, ctx)
            images, extra_source, notes = await self._maybe_screenshot(
                text, ctx, router, trail, trace, force_image
            )
            label = ctx.label + (f"，加上{extra_source}" if extra_source else "")

            # What changes least comes first (slow game sections, the
            # conversation), then the live game data and the question: the
            # start of the prompt stays the same and is cached by the provider.
            messages: list[ChatMessage] = []
            stable = ctx.stable_message()
            if stable:
                messages.append(ChatMessage("developer", stable))
            messages += self.conversation.messages()
            messages.append(
                ChatMessage(
                    "developer",
                    ctx.live_message(extra_source=extra_source, notes=notes),
                )
            )
            messages.append(ChatMessage("user", text, images))
            req = router.request(
                system_prompt(role, self.cfg.coach.teaching_level, self.depth),
                messages,
                cache_key=f"civ-mentor-{role}",
                on_attempt=trail.attempt,
                on_reasoning=trail.reasoning,
                on_status=trail.status,
            )
            effort: str | None = None
            if role == "strategist":
                effort = depth.effort
                if effort is not None:
                    req.effort_override = effort
                if depth.min_tokens:
                    req.max_output_tokens = max(req.max_output_tokens, depth.min_tokens)
            trail.typical = lambda backend: self._timings.get(
                TypicalTimes.key(backend, effort)
            )
            usage_before = self._usages(router)
            trace.mark(tr.LLM_REQUEST)
            deltas = router.stream(req)
            footer = f"\n（数据：{label}）"

            async def with_source() -> AsyncIterator[str]:
                async for delta in deltas:
                    yield delta
                if said[0]:  # the text is complete: the caption says where it came from
                    self.hud.show("answer", said[0] + footer)

            def show(partial: str) -> None:
                said[0] = partial
                trail.first_words()
                self.hud.show("answer", partial)
                self.emit("answer_partial", text=partial)
                if on_text:
                    on_text(partial)

            try:
                if (
                    speak
                    and self.parts.tts is not None
                    and self.parts.player is not None
                ):
                    answer = await self._speak(
                        with_source(), trace, show, ack_task=ack_task
                    )
                else:
                    answer = await self._collect(with_source(), trace, show)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("answer failed: %s", exc)
                if not trail.answering:
                    trail.failed(str(exc))
                self.hud.show("error", "模型暂时没回应")
                self.emit("error", text=f"模型暂时没回应：{str(exc)[:300]}")
                trace.meta["error"] = str(exc)[:200]
                self._finish(trace)
                if speak:
                    await self._speak_text("模型暂时没有回应，稍后再问一次。")
                return ""
        except asyncio.CancelledError:
            trace.meta["cancelled"] = True
            self._finish(trace)
            # Interrupted: the question stays remembered with what was said of
            # its answer, so the next question can add to it or refer back.
            self.conversation.add(text, said[0], turn=turn, interrupted=True)
            self.emit("answer_cancelled", text=said[0], remembered=True)
            raise
        finally:
            self._end_trail(trail)
            if ack_task is not None and not ack_task.done():
                ack_task.cancel()
        trail.first_words()  # an empty answer still ends the model step
        backend = getattr(router, "last_backend", None)
        trace.meta["backend"] = backend
        if trail.first_words_s is not None and not trail.slow_start and trail.backend:
            self._timings.update(
                TypicalTimes.key(trail.backend, effort), trail.first_words_s
            )
        self.conversation.add(text, answer, turn=turn)
        self.console(f"导师：{answer}")
        done: dict[str, Any] = {
            "text": answer,
            "role": role,
            "backend": backend,
            "seconds": round(asyncio.get_running_loop().time() - started, 1),
            "steps": trail.to_list(),
            "data_source": label,
            "memory": self.conversation.stats(),
        }
        if role == "strategist":
            done["depth"] = self.depth
        usage = self._usage_after(router, usage_before)
        if usage:
            done["usage"] = usage
        self.emit("answer_done", **done)
        self._finish(trace)
        return answer

    async def _maybe_screenshot(
        self,
        text: str,
        ctx: GameContext,
        router: Any,
        trail: StepTrail,
        trace: tr.UtteranceTrace,
        force_image: bool | None,
    ) -> tuple[list[ImageInput], str, str]:
        """The game screenshot, only when the game data cannot answer.

        Taken when the question is about the screen itself, or points at
        something while the mod has not said what the mouse is on, or when
        there is no game data at all. Returns (images, what to add to the
        data source, a note for the model).
        """
        takes_images = getattr(router, "takes_images", None)
        want = (
            force_image
            if force_image is not None
            else (
                self.cfg.vision.on_keypress
                and (
                    wants_screenshot(text, knows_cursor=self.store.knows_cursor())
                    or ctx.source == "none"
                )
                # a text-only model first in line: skip the screenshot altogether
                and (takes_images is None or takes_images())
            )
        )
        if not want or self.capture_fn is None:
            return [], "", ""
        trail.set("vision", "看画面")
        image, reason = await self._screenshot()
        if image is not None:
            trace.meta["image"] = True
            trail.set("vision", "附上画面", "done")
            return [image], "游戏截图", "（附图是玩家当前的游戏画面，红圈是鼠标位置。）"
        trail.set("vision", "没截到画面", "skip", detail=reason)
        return [], "", f"（没有附上游戏画面：{reason}）" if reason else ""

    @staticmethod
    def _usages(router: Any) -> dict[str, Any]:
        return {
            getattr(b, "name", ""): getattr(b, "last_usage", None)
            for b in getattr(router, "backends", None) or []
        }

    def _usage_after(self, router: Any, before: dict[str, Any]) -> dict[str, int]:
        """Tokens of the request just answered, when its backend reports them."""
        name = getattr(router, "last_backend", None)
        if not name:
            return {}
        usage = self._usages(router).get(name)
        if usage is None or usage is before.get(name):
            return {}
        return {
            "input": int(getattr(usage, "input_tokens", 0) or 0),
            "cached": int(getattr(usage, "cached_tokens", 0) or 0),
            "output": int(getattr(usage, "output_tokens", 0) or 0),
        }

    def _finish(self, trace: tr.UtteranceTrace) -> None:
        trace.mark(tr.DONE)
        if self.trace_log is not None:
            summary = self.trace_log.finish(trace)
            log.info("latency %s", summary)

    async def _collect(
        self,
        deltas: AsyncIterator[str],
        trace: tr.UtteranceTrace,
        show: Callable[[str], None],
    ) -> str:
        parts: list[str] = []
        async for delta in deltas:
            trace.mark(tr.LLM_FIRST_TOKEN)
            parts.append(delta)
            show("".join(parts))
        return "".join(parts)

    async def _synth(self, text: str) -> bytes:
        try:
            return await self.parts.tts.synthesize(text)
        except Exception as exc:
            log.warning("speech synthesis failed: %s", exc)
            return b""

    async def _phrase(self, text: str) -> bytes:
        """A fixed phrase (the "let me think" before deep analysis), synthesised once."""
        pcm = self._phrases.get(text)
        if pcm is None:
            pcm = await self._synth(text)
            if pcm:
                self._phrases[text] = pcm
        return pcm

    async def _speak(
        self,
        deltas: AsyncIterator[str],
        trace: tr.UtteranceTrace,
        show: Callable[[str], None],
        *,
        ack_task: asyncio.Future | None = None,
    ) -> str:
        """Speak sentence by sentence while the model is still writing."""
        player = self.parts.player
        player.queue.reset_progress()
        chunker = SentenceChunker()
        queue: asyncio.Queue[str | None] = asyncio.Queue()
        parts: list[str] = []

        async def produce() -> None:
            try:
                async for delta in deltas:
                    trace.mark(tr.LLM_FIRST_TOKEN)
                    parts.append(delta)
                    show("".join(parts))
                    for chunk in chunker.feed(delta):
                        trace.mark(tr.FIRST_CLAUSE)
                        await queue.put(chunk)
                for chunk in chunker.flush():
                    trace.mark(tr.FIRST_CLAUSE)
                    await queue.put(chunk)
            finally:
                await queue.put(None)

        producer = asyncio.ensure_future(produce())
        self._hud_speaking(True)  # the caption stays up while the answer is spoken
        try:
            if ack_task is not None:
                ack = await ack_task
                if ack:
                    player.enqueue(ack, tag="ack")
            while True:
                chunk = await queue.get()
                if chunk is None:
                    break
                pcm = await self._synth(chunk)
                if pcm:
                    trace.mark(tr.TTS_FIRST_AUDIO)
                    player.enqueue(pcm, tag=chunk)
            await producer
            await player.wait_idle()
        finally:
            self._hud_speaking(False)
            if not producer.done():
                producer.cancel()
            if ack_task is not None and not ack_task.done():
                ack_task.cancel()
        if player.queue.first_audio_at is not None:
            trace.mark(tr.PLAYBACK_START, at=player.queue.first_audio_at)
        return "".join(parts)

    async def _speak_text(self, text: str) -> None:
        if self.parts.tts is None or self.parts.player is None:
            return
        cleaned = clean_for_speech(text)
        if not cleaned:
            return
        pcm = await self._synth(cleaned)
        if pcm:
            self.parts.player.enqueue(pcm, tag="say")
            self._hud_speaking(True)
            try:
                await self.parts.player.wait_idle()
            finally:
                self._hud_speaking(False)

    async def say(self, text: str, *, kind: str = "remark") -> None:
        self.hud.show("answer", text)
        self.console(f"导师：{text}")
        self.emit("say", text=text, kind=kind)
        await self._speak_text(text)

    # ------------------------------------------------------------------
    # Proactive coaching
    # ------------------------------------------------------------------

    def _busy(self) -> bool:
        playing = self.parts.player is not None and self.parts.player.busy
        answering = self._answer_task is not None and not self._answer_task.done()
        testing = self._mic_test is not None
        return playing or answering or testing or self._recording is not None

    def activity(self) -> str:
        """listening | hearing | mic_test | answering | speaking | idle, for the control panel.

        listening: the talk key is down; hearing: and a voice has started.
        """
        if self._mic_test is not None:
            return "mic_test"
        if self._recording is not None:
            return (
                "hearing"
                if getattr(self._recording_mic, "voiced", False)
                else "listening"
            )
        if self._answer_task is not None and not self._answer_task.done():
            return "answering"
        if self.parts.player is not None and self.parts.player.busy:
            return "speaking"
        return "idle"

    def _routers(self) -> list[Any]:
        """Every distinct router (the briefing stage may share the fast one)."""
        out: list[Any] = []
        for router in (self.parts.fast, self.parts.strategist, self.parts.briefing):
            if router is not None and all(router is not r for r in out):
                out.append(router)
        return out

    async def turn_briefing(self, turn: int | None, *, force: bool = False) -> None:
        router = self.parts.briefing or self.parts.fast
        if router is None or not getattr(router, "backends", None):
            if force:
                self.emit("error", text="回合提醒没有可用的模型（见“模型”页）")
            return
        if not force and not self.cfg.coach.turn_briefing:
            return
        key = turn if turn is not None else -1
        if not force:
            if key in self._briefed_turns:
                return
            self._briefed_turns.add(key)
            await asyncio.sleep(TURN_BRIEFING_DELAY_S)
            if (
                self._busy()
                or self._proactive.get(key, 0) >= self.cfg.coach.max_proactive_per_turn
            ):
                return
        context = await self.briefing.build(
            max_chars=min(6000, self.cfg.coach.briefing_max_chars)
        )
        messages = [
            ChatMessage(
                "developer", "当前对局数据（只包含玩家自己能看到的信息）：\n" + context
            ),
            ChatMessage("user", "新回合开始了，有什么最该提醒我的？"),
        ]
        req = router.request(
            system_prompt("briefing", self.cfg.coach.teaching_level),
            messages,
            cache_key="civ-mentor-briefing",
        )
        trace = tr.UtteranceTrace("briefing")
        trace.mark(tr.LLM_REQUEST)
        try:
            text = (await router.complete(req)).strip()
        except Exception as exc:
            log.info("turn briefing skipped: %s", exc)
            if force:
                self.emit("error", text=f"回合提醒失败：{str(exc)[:200]}")
            return
        trace.mark(tr.LLM_FIRST_TOKEN)
        if is_nothing(text):
            if force:
                await self.say("眼下没有特别需要提醒的。", kind="briefing")
            return
        if not force and self._busy():
            return
        self._proactive[key] = self._proactive.get(key, 0) + 1
        await self.say(text, kind="briefing")
        self._finish(trace)

    async def _on_events(self, events: list[StoreEvent]) -> None:
        for ev in events:
            if ev.kind == "local_turn_begin":
                self._spawn(self.turn_briefing(ev.data.get("turn")))
            elif (
                ev.kind == "turn_clock"
                and ev.data.get("event") == "turn_started"
                and not self.store.observer_alive()
            ):
                self._spawn(self.turn_briefing(ev.data.get("turn")))
            elif ev.kind == "war" and ev.data.get("to") == self.store.local_player:
                attacker = ev.data.get("from")
                label = (
                    self.store.player_label(attacker)
                    if isinstance(attacker, int)
                    else "有玩家"
                )
                self._spawn(self.say(f"注意，{label}向你宣战了！", kind="alert"))
            elif ev.kind == "analyze_request":
                self.request_analysis(ev.data.get("turn"), since=ev.at)
            elif ev.kind == "depth":  # the in-game panel's 快 / 中 / 深 buttons
                level = ev.data.get("level")
                if isinstance(level, str):
                    self.set_depth(level, source="game")

    # ------------------------------------------------------------------
    # Background loops
    # ------------------------------------------------------------------

    async def poll_game_once(self) -> list[StoreEvent]:
        if self.feeds is None:
            return []
        lua_lines, net_lines = await asyncio.to_thread(self.feeds.read)
        events = self.store.ingest_lua_lines(lua_lines) + self.store.ingest_net_lines(
            net_lines
        )
        if self._live and events:
            await self._on_events(events)
        if not self._live and self.feeds.lua.caught_up and self.feeds.net.caught_up:
            # Older lines were history; from now on events are live.
            self._live = True
        return events

    async def game_loop(self) -> None:
        interval = max(0.05, self.cfg.game.poll_ms / 1000.0)
        while not self._stopping.is_set():
            try:
                await self.poll_game_once()
            except Exception:
                log.exception("game data poll failed")
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    async def window_loop(self) -> None:
        if self.window_fn is None:
            return
        while not self._stopping.is_set():
            try:
                state = await asyncio.to_thread(self.window_fn)
                mode = getattr(state, "mode", "unknown")
                if mode != self.window_mode:
                    self.window_mode = mode
                    label = state.label() if hasattr(state, "label") else mode
                    self.console(f"游戏窗口：{label}")
                    self.hud.suspend(mode == "exclusive")
            except Exception:
                log.debug("window check failed", exc_info=True)
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=WINDOW_CHECK_S)
            except asyncio.TimeoutError:
                pass

    async def check_devices_once(self, pending: bool = False) -> bool:
        """One look at Windows' default devices; reopens the streams when they changed.

        A change while the key is held waits until it is released (pass the
        returned value back in as ``pending``).
        """
        devices = self.parts.devices
        if devices is None:
            return False
        if await asyncio.to_thread(devices.changed):
            pending = True
        if not pending or self._recording is not None or self._mic_test is not None:
            return pending
        mic, player, notes = await asyncio.to_thread(
            devices.reopen, self.parts.mic, self.parts.player
        )
        self.parts.mic, self.parts.player = mic, player
        info = devices.describe(mic, player)
        self.emit("devices", **info, notes=notes)
        self.console(
            "已跟随 Windows 换声音设备："
            f"麦克风 {info['input'] or '不可用'}，扬声器 {info['output'] or '不可用'}"
        )
        return False

    async def device_loop(self) -> None:
        """Follow Windows' default microphone and speaker while running."""
        devices = self.parts.devices
        if devices is None or not devices.follows_system:
            return
        pending = False
        while not self._stopping.is_set():
            try:
                pending = await self.check_devices_once(pending)
            except Exception:
                log.warning("following Windows' sound devices failed", exc_info=True)
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=DEVICE_CHECK_S)
            except asyncio.TimeoutError:
                pass

    async def _warm_speech(self, warm: Callable[[], Any] | None) -> None:
        try:
            if warm is not None:
                await warm()
            else:
                await self._synth("好")
            strategist = self.parts.strategist
            if strategist is not None and getattr(strategist, "backends", None):
                await self._phrase(ACK_PHRASE)  # said before every deep analysis
        except Exception:
            log.debug("speech warm-up failed", exc_info=True)

    def stop(self) -> None:
        self._stopping.set()

    async def run(
        self,
        *,
        hotkeys: list[str] | None = None,
        key_down: Callable[[int], bool] | None = None,
    ) -> None:
        """Run until :meth:`stop` is called (or the task is cancelled)."""
        from civ_mcp.mentor.audio.hotkey import PushToTalkPoller

        self._loop = asyncio.get_running_loop()
        loop = self._loop
        poller = None
        # With sound devices the key is watched even when there is no microphone
        # (yet): pressing it then says why nothing is recorded, and a microphone
        # plugged in later (Windows' default changes) works without a restart.
        uses_audio = self.parts.mic is not None or self.parts.devices is not None
        if uses_audio and (key_down is not None or sys.platform == "win32"):
            poller = PushToTalkPoller(
                hotkeys or self.cfg.hotkey.push_to_talk,
                on_press=lambda: loop.call_soon_threadsafe(self.ptt_down),
                on_release=lambda: loop.call_soon_threadsafe(self.ptt_up),
                poll_ms=self.cfg.hotkey.poll_ms,
                key_down=key_down,
            )
            poller.start()
        # The spare processes of command-line models start with the depth's effort.
        self._apply_depth()
        for router in self._routers():
            self._spawn(router.prewarm())
        if self.parts.tts is not None:
            # The first edge-tts request pays import and DNS/TLS set-up (~5.7 s measured); do it now.
            warm = getattr(self.parts.tts, "warmup", None)
            self._spawn(self._warm_speech(warm))
        loops = [
            asyncio.ensure_future(self.game_loop()),
            asyncio.ensure_future(self.window_loop()),
            asyncio.ensure_future(self.device_loop()),
        ]
        self.hud.show("idle", "导师已就绪，按住说话键提问")
        try:
            await self._stopping.wait()
        finally:
            if poller is not None:
                poller.stop()
            for task in loops + list(self._background):
                task.cancel()
            await asyncio.gather(
                *loops, *list(self._background), return_exceptions=True
            )
            for router in self._routers():
                with contextlib.suppress(Exception):
                    await router.aclose()  # stops warm CLI processes
            self.hud.close()
