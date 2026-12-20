"""Voice mentor: text chunking, logs, config, audio buffers, hotkey, model backends and the answer loop.

Everything here runs offline: no microphone, speakers, game or network.
"""

from __future__ import annotations

import asyncio
import json
import sys
import textwrap
import time

import pytest

from civ_mcp.mentor import config as mc
from civ_mcp.mentor import trace as tr
from civ_mcp.mentor.audio.hotkey import PushToTalkPoller, parse_combo
from civ_mcp.mentor.audio.mic import SegmentBuffer
from civ_mcp.mentor.audio.player import PcmQueue
from civ_mcp.mentor.brain.mentor import Mentor, MentorParts
from civ_mcp.mentor.brain.prompts import is_nothing, wants_screenshot, wants_strategist
from civ_mcp.mentor.game.briefing import BriefingBuilder
from civ_mcp.mentor.game.capture import classify_mode
from civ_mcp.mentor.game.store import GameStore, StoreEvent
from civ_mcp.mentor.game.tailer import FileTailer
from civ_mcp.mentor.game.turnclock import TurnClock
from civ_mcp.mentor.llm.base import BackendError, ChatMessage, ChatRequest
from civ_mcp.mentor.llm.router import RoleRouter
from civ_mcp.mentor.tts.chunker import SentenceChunker, clean_for_speech

# ---------------------------------------------------------------------------
# Speech text
# ---------------------------------------------------------------------------


def test_clean_for_speech_strips_markup_coordinates_and_turns():
    assert (
        clean_for_speech("**先**把 `学院` 建在(12,34)旁边，T86 前完成")
        == "先把 学院 建在旁边，第86回合 前完成"
    )
    assert clean_for_speech("- 第一步\n- 第二步") == "第一步 第二步"
    assert clean_for_speech("🙂…") == ""


def test_chunker_emits_first_clause_early_and_respects_numbers():
    ch = SentenceChunker()
    assert ch.feed("好的，") == []  # too short to speak on its own
    assert ch.feed("先把开拓者派出去，") == [
        "好的，先把开拓者派出去，"
    ]  # first clause goes at a comma
    out = []
    for piece in ["然后", "花1,000金", "买建造者！最后"]:
        out += ch.feed(piece)
    out += ch.flush()
    assert out == ["然后花1,000金买建造者！", "最后"]  # no cut inside "1,000"


# ---------------------------------------------------------------------------
# Log reading
# ---------------------------------------------------------------------------


def test_tailer_reads_appends_partial_lines_and_truncation(tmp_path):
    path = tmp_path / "Lua.log"
    tail = FileTailer(path)
    assert tail.poll() == [] and tail.caught_up
    path.write_bytes(b"one\r\ntwo\nthr")
    assert tail.poll() == ["one", "two"]
    assert tail.caught_up
    with open(path, "ab") as fh:
        fh.write("ee\n中文\n".encode())
    assert tail.poll() == ["three", "中文"]
    path.write_bytes(b"new\n")  # the game rewrites Lua.log on launch
    assert tail.poll() == ["new"]
    assert tail.resets == 1


def test_turn_clock_tracks_turns_players_and_local_end():
    clock = TurnClock(local_player=0)
    kinds = []
    for line in [
        "[0.1] Game Turn: 12",
        "Player 0 set TurnActive 1",
        "Player 2 set TurnActive 1",
        "m_playerID(2) NETWORK_NAME=Char{老王@123}",
        "SEND: PlayerTurnComplete: ePlayer = 0",
        "Player 0 set TurnActive 0",
        "Player 2 set TurnActive 0",
        "Turn Phase: End of Game Turn",
    ]:
        kinds += [e.kind for e in clock.feed(line)]
    assert kinds == [
        "turn_started",
        "player_resumed",
        "player_resumed",
        "player_name",
        "local_ended",
        "player_ended",
        "player_ended",
        "all_ended",
        "all_ended",
    ]
    assert clock.state.names[2] == "老王" and clock.state.local_ended
    clock.feed("Game Turn: 13")
    assert clock.state.turn == 13 and not clock.state.local_ended


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def test_config_template_round_trips_to_defaults(tmp_path):
    path = mc.write_default_config(tmp_path / "mentor.toml")
    with pytest.raises(FileExistsError):
        mc.write_default_config(path)
    loaded = mc.load_config(path)
    default = mc.MentorConfig()
    for section in ("hotkey", "audio", "stt", "tts", "vision", "game", "coach", "hud"):
        assert getattr(loaded, section) == getattr(default, section), section
    assert loaded.roles == default.roles
    assert loaded.providers == default.providers
    assert loaded.source_path == path


def test_config_ignores_unknown_keys_and_rejects_bad_types(caplog):
    cfg = mc.config_from_dict({"audio": {"preroll": 300, "preroll_ms": 200}})
    assert cfg.audio.preroll_ms == 200
    assert "audio.preroll" in caplog.text
    with pytest.raises(ValueError):
        mc.config_from_dict({"audio": {"preroll_ms": "lots"}})


def test_secret_prefers_environment(monkeypatch):
    cfg = mc.MentorConfig()
    monkeypatch.setenv("OPENAI_API_KEY", " sk-test ")
    assert mc.get_secret(cfg, "openai") == "sk-test"


# ---------------------------------------------------------------------------
# Audio buffers and hotkey
# ---------------------------------------------------------------------------


def test_segment_buffer_keeps_preroll():
    buf = SegmentBuffer(block_ms=20, preroll_ms=40)
    for b in (b"\x01\x00" * 4, b"\x02\x00" * 4, b"\x03\x00" * 4):
        buf.push(b)
    buf.begin()
    buf.push(b"\x04\x00" * 4)
    data = buf.end()
    assert (
        data == b"\x02\x00" * 4 + b"\x03\x00" * 4 + b"\x04\x00" * 4
    )  # two blocks of pre-roll


def test_pcm_queue_tracks_progress_and_pads_silence():
    q = PcmQueue()
    q.enqueue(b"\x01\x00\x02\x00", tag="a")
    q.enqueue(b"\x03\x00", tag="b")
    assert q.busy
    assert q.read(4) == b"\x01\x00\x02\x00"
    assert q.read(4) == b"\x03\x00\x00\x00"
    assert q.progress.started == ["a", "b"] and q.progress.finished == ["a", "b"]
    assert not q.busy and q.first_audio_at is not None
    q.enqueue(b"\x05\x00", tag="c")
    q.clear()
    assert not q.busy


def test_push_to_talk_edges_with_combo_and_alternative_key():
    held: set[int] = set()
    events: list[str] = []
    poller = PushToTalkPoller(
        ["ctrl+space", "xbutton2"],
        lambda: events.append("down"),
        lambda: events.append("up"),
        key_down=lambda vk: vk in held,
    )
    ctrl, space = parse_combo("ctrl+space")
    held.add(ctrl)
    poller.poll_once()
    held.add(space)
    poller.poll_once()
    poller.poll_once()
    held.clear()
    poller.poll_once()
    held.add(parse_combo("mouse5")[0])
    poller.poll_once()
    assert events == ["down", "up", "down"]


# ---------------------------------------------------------------------------
# Routing and backends
# ---------------------------------------------------------------------------


class _FakeBackend:
    def __init__(self, name, pieces=(), fail_after=None, error="boom"):
        self.name = name
        self.model = "m"
        self.pieces = list(pieces)
        self.fail_after = fail_after
        self.error = error
        self.calls = 0

    async def stream(self, req):
        self.calls += 1
        for i, p in enumerate(self.pieces):
            if self.fail_after is not None and i >= self.fail_after:
                raise BackendError(self.error)
            yield p
        if self.fail_after is not None and self.fail_after >= len(self.pieces):
            raise BackendError(self.error)

    async def prewarm(self):
        pass

    async def aclose(self):
        pass


def _role():
    return mc.RoleConfig(chain=["x"], max_output_tokens=100)


def test_router_falls_back_only_before_any_text():
    bad = _FakeBackend("bad", fail_after=0)
    good = _FakeBackend("good", ["你", "好"])
    router = RoleRouter("fast", _role(), [bad, good])
    req = router.request("sys", [ChatMessage("user", "q")])
    assert asyncio.run(router.complete(req)) == "你好"
    assert router.last_backend == "good"
    # The failed backend now cools down and is tried last.
    assert asyncio.run(router.complete(req)) == "你好" and bad.calls == 1

    mid = _FakeBackend("mid", ["半句"], fail_after=1)
    router2 = RoleRouter("fast", _role(), [mid, _FakeBackend("spare", ["不该出现"])])
    with pytest.raises(BackendError):
        asyncio.run(router2.complete(router2.request("s", [ChatMessage("user", "q")])))


def test_router_without_backends_explains_why():
    router = RoleRouter("fast", _role(), [], unavailable={"openai:m": "no API key"})
    with pytest.raises(BackendError, match="no API key"):
        asyncio.run(router.complete(router.request("s", [])))


def test_router_reports_each_model_it_asks_and_why_it_moved_on():
    bad = _FakeBackend("sf:deepseek-ai/DeepSeek-V3", fail_after=0, error="timed out")
    good = _FakeBackend("qodercn:DeepSeek-Flash", ["好"])
    router = RoleRouter("fast", _role(), [bad, good])
    asked: list[tuple[str, str, str]] = []
    req = router.request(
        "s",
        [ChatMessage("user", "q")],
        on_attempt=lambda *args: asked.append(args),
    )
    assert asyncio.run(router.complete(req)) == "好"
    assert asked == [
        ("sf:deepseek-ai/DeepSeek-V3", "", ""),
        ("qodercn:DeepSeek-Flash", "sf:deepseek-ai/DeepSeek-V3", "timed out"),
    ]

    def broken(*args):
        raise RuntimeError("a display bug")

    # A failing progress hook never costs the answer.
    req2 = router.request("s", [ChatMessage("user", "q")], on_attempt=broken)
    assert asyncio.run(router.complete(req2)) == "好"


@pytest.mark.parametrize(
    "chunks",
    [
        ["<think>先看地形。</think>\n\n先造侦察兵。"],
        ["<thi", "nk>先看", "地形。</th", "ink>", "\n", "先造侦察兵。"],
        ["  <think>", "先看地形。", "</think>先造", "侦察兵。"],
    ],
)
def test_a_leading_think_block_is_reasoning_not_answer(chunks):
    from civ_mcp.mentor.llm.base import ThinkSplitter

    splitter = ThinkSplitter()
    out = [piece for chunk in chunks for piece in splitter.feed(chunk)]
    out += splitter.flush()
    assert "".join(t for kind, t in out if kind == "think") == "先看地形。"
    assert "".join(t for kind, t in out if kind == "text") == "先造侦察兵。"


def test_text_that_merely_mentions_think_is_kept():
    from civ_mcp.mentor.llm.base import ThinkSplitter

    splitter = ThinkSplitter()
    out = splitter.feed("用 <think> 标签") + splitter.flush()
    assert out == [("text", "用 <think> 标签")]
    assert ThinkSplitter().feed("<b>粗体</b>") == [("text", "<b>粗体</b>")]


def test_chat_backend_keeps_reasoning_out_of_the_answer():
    from types import SimpleNamespace

    from civ_mcp.mentor.llm.openai_backend import OpenAIChatBackend

    def chunk(content=None, **extra):
        delta = SimpleNamespace(content=content, **extra)
        return SimpleNamespace(choices=[SimpleNamespace(delta=delta)])

    streams = [
        # DeepSeek / SiliconFlow: a separate reasoning_content field
        [
            chunk(reasoning_content="先看"),
            chunk(reasoning_content="金币。"),
            chunk("买开拓者。"),
        ],
        # OpenRouter: reasoning
        [chunk(reasoning="先看金币。"), chunk("买开拓者。")],
        # a server that leaves the reasoning in the text
        [chunk("<think>先看"), chunk("金币。</think>"), chunk("\n买开拓者。")],
    ]

    class _Completions:
        async def create(self, **params):
            items = streams.pop(0)

            async def gen():
                for item in items:
                    yield item

            return gen()

    client = SimpleNamespace(chat=SimpleNamespace(completions=_Completions()))
    backend = OpenAIChatBackend(client, "deepseek-ai/DeepSeek-V3", name="sf")
    for _ in range(3):
        thoughts: list[str] = []
        req = ChatRequest(
            system="s",
            messages=[ChatMessage("user", "q")],
            on_reasoning=thoughts.append,
        )

        async def go(req=req):
            return "".join([d async for d in backend.stream(req)])

        assert asyncio.run(go()) == "买开拓者。"
        assert "".join(thoughts) == "先看金币。"


def test_step_trail_is_brief_and_throttles_the_reasoning_line():
    from civ_mcp.mentor.brain.steps import GIST_MAX, StepTrail, latest_sentence

    now = [0.0]
    changes: list[str] = []
    trail = StepTrail(lambda t: changes.append(t.line()), clock=lambda: now[0])
    trail.set("stt", "识别语音")
    assert trail.caption() == "思考中……\n识别语音…"
    now[0] = 0.6
    trail.set("stt", "识别 0.6 秒", "done")
    trail.question = "下一步造什么？"
    trail.set("context", "第 42 回合局势", "done")
    trail.attempt("sf:deepseek-ai/DeepSeek-V3")
    assert trail.line() == "识别 0.6 秒 · 第 42 回合局势 · 问 DeepSeek-V3…"
    trail.reasoning("玩家问下一步造什么，我要先看")
    assert trail.gist == ""  # no finished sentence yet
    trail.reasoning("生产力。然后")
    assert trail.gist == "玩家问下一步造什么，我要先看生产力"
    trail.reasoning("比较两个选择。")
    assert trail.gist == "玩家问下一步造什么，我要先看生产力"  # too soon to change
    now[0] = 1.2
    trail.reasoning("再想想。")
    assert trail.gist == "再想想"
    assert trail.caption().splitlines() == [
        "你：下一步造什么？",
        "识别 0.6 秒 · 第 42 回合局势 · 问 DeepSeek-V3…",
        "“再想想”",
    ]
    now[0] = 3.1
    trail.first_words()
    assert trail.gist == "" and trail.answering
    assert trail.to_list()[-1] == {
        "id": "model",
        "text": "DeepSeek-V3 2.5 秒",
        "state": "done",
    }
    trail.reasoning("答完以后的思考不再显示。")
    assert trail.gist == ""
    long = latest_sentence("前文。" + "很" * 80 + "长。")
    assert len(long) == GIST_MAX + 1 and long.endswith("…")
    assert latest_sentence("**先** 看 `金币`。") == "先 看 金币"


def test_openai_responses_backend_streams_text_from_sse():
    httpx2 = pytest.importorskip("httpx2")
    openai = pytest.importorskip("openai")  # the mentor extra; CI installs without it

    from civ_mcp.mentor.llm.base import ImageInput
    from civ_mcp.mentor.llm.openai_backend import OpenAIResponsesBackend

    seen = {}

    def sse(obj):
        return f"event: {obj['type']}\ndata: {json.dumps(obj, ensure_ascii=False)}\n\n"

    def handler(request):
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        body = sse(
            {
                "type": "response.created",
                "sequence_number": 0,
                "response": {
                    "id": "r1",
                    "object": "response",
                    "status": "in_progress",
                    "output": [],
                },
            }
        )
        for i, piece in enumerate(["先造", "开拓者。"]):
            body += sse(
                {
                    "type": "response.output_text.delta",
                    "sequence_number": i + 1,
                    "item_id": "m",
                    "output_index": 0,
                    "content_index": 0,
                    "delta": piece,
                }
            )
        body += sse(
            {
                "type": "response.completed",
                "sequence_number": 9,
                "response": {
                    "id": "r1",
                    "object": "response",
                    "status": "completed",
                    "output": [],
                    "usage": {
                        "input_tokens": 50,
                        "output_tokens": 6,
                        "total_tokens": 56,
                        "input_tokens_details": {"cached_tokens": 32},
                    },
                },
            }
        )
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, content=body.encode()
        )

    client = openai.AsyncOpenAI(
        api_key="test",
        base_url="http://test.local/v1",
        http_client=openai.DefaultAsyncHttpxClient(
            transport=httpx2.MockTransport(handler)
        ),
    )
    backend = OpenAIResponsesBackend(client, "gpt-6-luna")
    req = ChatRequest(
        system="你是导师",
        messages=[
            ChatMessage("developer", "数据"),
            ChatMessage("user", "先造什么？", [ImageInput(b"\xff\xd8jpeg")]),
        ],
        reasoning_effort="none",
        cache_key="civ-mentor-fast",
    )

    async def go():
        return [d async for d in backend.stream(req)]

    assert asyncio.run(go()) == ["先造", "开拓者。"]
    body = seen["body"]
    assert seen["path"].endswith("/responses")
    assert body["stream"] is True and body["store"] is False
    assert body["instructions"] == "你是导师" and body["model"] == "gpt-6-luna"
    assert body["prompt_cache_key"] == "civ-mentor-fast"
    assert body["reasoning"] == {"effort": "none"}
    user = body["input"][-1]
    assert user["role"] == "user" and any(
        part.get("type") == "input_image" for part in user["content"]
    )


FAKE_QODER = textwrap.dedent(
    r"""
    import json, sys
    args = sys.argv[1:]
    log = open(args[0], "w", encoding="utf-8")
    json.dump(args[1:], log, ensure_ascii=False)
    log.close()
    def send(obj):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    for raw in sys.stdin:
        msg = json.loads(raw)
        if msg.get("type") == "control_request":
            pass  # like qoderclicn 1.1.113: the initialize request gets no reply
        elif msg.get("type") == "user":
            open(args[0] + ".prompt", "w", encoding="utf-8").write(msg["message"]["content"])
            send({"type": "control_request", "request_id": "t1", "request": {"subtype": "can_use_tool", "tool_name": "Bash"}})
            send({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "开局要先探路。"}}})
            for piece in ["先造", "侦察兵。"]:
                send({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": piece}}})
            send({"type": "assistant", "message": {"content": [{"type": "text", "text": "先造侦察兵。"}]}})
            send({"type": "result", "subtype": "success", "is_error": False, "result": "先造侦察兵。"})
        elif msg.get("type") == "control_response":
            open(args[0] + ".deny", "w", encoding="utf-8").write(json.dumps(msg, ensure_ascii=False))
    """
)


def _fake_qoder_backend(tmp_path, **kwargs):
    from civ_mcp.mentor.llm.cli_backend import QoderProtocol, StreamJsonCliBackend

    script = tmp_path / "fake_qoder.py"
    script.write_text(FAKE_QODER, encoding="utf-8")
    argv_log = tmp_path / "argv.json"

    class Proto(QoderProtocol):
        def argv(self):
            return [str(script), str(argv_log)] + super().argv()

    return StreamJsonCliBackend(
        "qodercn", sys.executable, Proto(model="auto"), workdir=tmp_path, **kwargs
    ), argv_log


def test_qoder_cli_backend_speaks_stream_json(tmp_path):
    from civ_mcp.mentor.llm.cli_backend import BASE_SYSTEM

    backend, argv_log = _fake_qoder_backend(tmp_path)
    thoughts: list[str] = []
    req = ChatRequest(
        system="导师：说中文",
        messages=[ChatMessage("user", "开局先造什么？")],
        timeout_s=30,
        on_reasoning=thoughts.append,
    )

    async def go():
        return [d async for d in backend.stream(req)]

    t0 = time.perf_counter()
    assert "".join(asyncio.run(go())) == "先造侦察兵。"
    assert thoughts == ["开局要先探路。"]  # the model's reasoning is not answer text
    assert (
        time.perf_counter() - t0 < 15
    )  # the unanswered initialize request is not waited for
    args = json.loads(argv_log.read_text(encoding="utf-8"))
    assert args[args.index("--tools") + 1] == ""  # all tools disabled
    assert (
        args[args.index("--system-prompt") + 1] == BASE_SYSTEM
    )  # fixed, so a warm spare fits any role
    assert (
        "--no-session-persistence" in args and args[args.index("--model") + 1] == "auto"
    )
    prompt = (tmp_path / "argv.json.prompt").read_text(encoding="utf-8")
    assert prompt.startswith("【回答规则】\n导师：说中文") and prompt.endswith(
        "开局先造什么？"
    )
    deny = json.loads((tmp_path / "argv.json.deny").read_text(encoding="utf-8"))
    assert deny["response"]["response"]["behavior"] == "deny"


def test_qoder_warm_spare_is_used_and_replaced(tmp_path):
    backend, _ = _fake_qoder_backend(tmp_path, spare_check_s=0.05)
    req = ChatRequest(
        system="规则", messages=[ChatMessage("user", "问题")], timeout_s=30
    )

    async def go():
        await backend.prewarm()
        for _ in range(200):
            if backend._spare is not None:
                break
            await asyncio.sleep(0.02)
        first = backend._spare
        assert first is not None and first.alive
        answer = "".join([d async for d in backend.stream(req)])
        assert backend._spare is not first  # the spare answered and was not reused
        for _ in range(200):
            if backend._spare is not None:
                break
            await asyncio.sleep(0.02)
        second = backend._spare
        assert second is not None and second.alive  # a new spare is waiting
        await backend.aclose()
        assert backend._spare is None and not second.alive
        return answer

    assert asyncio.run(go()) == "先造侦察兵。"


def test_dead_spare_falls_back_to_a_fresh_process(tmp_path):
    backend, _ = _fake_qoder_backend(tmp_path, spare_check_s=60)
    req = ChatRequest(
        system="规则", messages=[ChatMessage("user", "问题")], timeout_s=30
    )

    async def go():
        await backend.prewarm()
        for _ in range(200):
            if backend._spare is not None:
                break
            await asyncio.sleep(0.02)
        spare = backend._spare
        spare.proc.stdin.close()  # the fake exits when its input closes
        await spare.proc.wait()
        answer = "".join([d async for d in backend.stream(req)])
        await backend.aclose()
        return answer

    assert asyncio.run(go()) == "先造侦察兵。"


def test_qoder_cli_lookup_rejects_the_ide_launcher(tmp_path, monkeypatch):
    from civ_mcp.mentor.llm import cli_backend

    ide_bin = tmp_path / "Qoder CN IDE" / "bin"
    ide_bin.mkdir(parents=True)
    (ide_bin / "code.cmd").write_text("@echo off")
    (ide_bin / "qodercn.cmd").write_text("@echo off")
    monkeypatch.setattr(
        cli_backend.Path, "home", staticmethod(lambda: tmp_path / "home")
    )
    monkeypatch.setattr(
        cli_backend.shutil,
        "which",
        lambda name: str(ide_bin / "qodercn.cmd") if name == "qodercn" else None,
    )
    path, reason = cli_backend.resolve_qoder_cli("", tmp_path / "nobin")
    assert path is None and "IDE" in reason
    real = tmp_path / "bin" / "qoderclicn.exe"
    real.parent.mkdir()
    real.write_bytes(b"MZ")
    assert cli_backend.resolve_qoder_cli("", tmp_path / "bin") == (str(real), "")


# ---------------------------------------------------------------------------
# Prompts, window mode
# ---------------------------------------------------------------------------


def test_routing_and_screenshot_heuristics():
    assert wants_strategist("详细分析一下我们怎么赢") and not wants_strategist(
        "这个单位该去哪"
    )
    assert wants_screenshot("这个城市下一步造什么") and not wants_screenshot(
        "现在科技该点什么"
    )
    assert is_nothing("无。") and not is_nothing("先造开拓者")


@pytest.mark.parametrize(
    "client,monitor,caption,state,expected",
    [
        ((0, 0, 1920, 1080), (0, 0, 1920, 1080), False, 3, "exclusive"),
        ((0, 0, 1920, 1080), (0, 0, 1920, 1080), False, 5, "borderless"),
        ((0, 0, 1920, 1080), (0, 0, 1920, 1080), False, None, "borderless"),
        ((100, 100, 1280, 720), (0, 0, 1920, 1080), True, 5, "windowed"),
        ((0, 0, 1920, 1080), None, False, 3, "unknown"),
    ],
)
def test_window_mode_classification(client, monitor, caption, state, expected):
    assert classify_mode(client, monitor, caption, state) == expected


# ---------------------------------------------------------------------------
# The answer loop, with fakes for speech and models
# ---------------------------------------------------------------------------


class _Router:
    def __init__(self, pieces, delay=0.0, complete_text="先把空闲的建造者派出去。"):
        self.pieces = pieces
        self.delay = delay
        self.backends = [object()]
        self.last_backend = "fake"
        self.requests = []
        self.complete_text = complete_text

    def request(self, system, messages, **kw):
        req = ChatRequest(system=system, messages=messages, **kw)
        self.requests.append(req)
        return req

    async def stream(self, req):
        for p in self.pieces:
            if self.delay:
                await asyncio.sleep(self.delay)
            yield p

    async def complete(self, req):
        return self.complete_text

    async def prewarm(self):
        pass


class _TTS:
    name = "fake"
    sample_rate = 24000

    def __init__(self):
        self.spoken = []

    async def synthesize(self, text):
        self.spoken.append(text)
        return b"\x01\x00" * 240


class _Player:
    def __init__(self):
        self.queue = PcmQueue()

    def enqueue(self, pcm, tag=None):
        self.queue.enqueue(pcm, tag)

    def stop(self):
        self.queue.clear()

    @property
    def busy(self):
        return self.queue.busy

    async def wait_idle(self):
        while self.queue.busy:
            self.queue.read(480)
            await asyncio.sleep(0.001)


def _mentor(router, tmp_path, strategist=None, **kwargs):
    cfg = mc.MentorConfig()
    cfg.data_dir = tmp_path
    store = GameStore(local_player=0)
    briefing = BriefingBuilder(store)

    async def no_external():
        return ""

    briefing.external_briefing = no_external  # type: ignore[method-assign]
    parts = MentorParts(
        tts=_TTS(), fast=router, strategist=strategist, player=_Player()
    )
    return Mentor(
        cfg,
        parts,
        store=store,
        briefing=briefing,
        trace_log=tr.TraceLog(tmp_path / "trace.jsonl"),
        **kwargs,
    )


def test_answer_speaks_sentence_by_sentence_and_remembers(tmp_path):
    router = _Router(["好的，", "先造开拓者。", "然后研究", "制陶术。"])
    m = _mentor(router, tmp_path)
    answer = asyncio.run(m.answer("开局先造什么？"))
    assert answer == "好的，先造开拓者。然后研究制陶术。"
    assert m.parts.tts.spoken == ["好的，先造开拓者。", "然后研究制陶术。"]
    assert m.conversation.pairs[-1] == ("开局先造什么？", answer)
    req = router.requests[-1]
    assert [msg.role for msg in req.messages] == ["developer", "user"]
    assert "实时状态" in req.messages[0].text and req.cache_key == "civ-mentor-fast"
    rec = m.trace_log.recent()[-1]
    assert (
        rec["role"] == "fast"
        and rec["llm_first_token_ms"] is not None
        and rec["to_audio_ms"] is not None
    )

    asyncio.run(m.answer("那第二座城呢？"))
    roles = [msg.role for msg in router.requests[-1].messages]
    assert roles == [
        "user",
        "assistant",
        "developer",
        "user",
    ]  # history before fresh game data


class _Caption:
    def __init__(self):
        self.shown: list[tuple[str, str]] = []

    def show(self, state, text=""):
        self.shown.append((state, text))

    def suspend(self, hidden):
        pass

    def close(self):
        pass


def test_answer_shows_brief_steps_and_the_models_latest_thought(tmp_path):
    class _Thinker(_FakeBackend):
        async def stream(self, req):
            self.calls += 1
            for piece in ["用户问开局，", "我先看看首都周围的地形。", "然后"]:
                req.on_reasoning(piece)
            for p in self.pieces:
                yield p

    bad = _FakeBackend("sf:deepseek-ai/DeepSeek-V3", fail_after=0, error="timed out")
    router = RoleRouter(
        "fast", _role(), [bad, _Thinker("qodercn:DeepSeek-Flash", ["先造侦察兵。"])]
    )
    events: list[tuple[str, dict]] = []
    hud = _Caption()
    m = _mentor(
        router,
        tmp_path,
        hud=hud,
        on_event=lambda kind, data: events.append((kind, data)),
    )
    assert asyncio.run(m.answer("开局先造什么？")) == "先造侦察兵。"

    kinds = [kind for kind, _ in events]
    assert kinds[0] == "question" and kinds[-1] == "answer_done"
    steps = [data for kind, data in events if kind == "step"]
    assert [s["steps"][-1]["text"] for s in steps[:4]] == [
        "读局势",
        "没有对局数据",
        "问 DeepSeek-V3",
        "改问 DeepSeek-Flash",
    ]
    assert steps[3]["steps"][-1]["detail"] == "DeepSeek-V3 没回应：timed out"
    assert any(s["gist"] == "用户问开局，我先看看首都周围的地形" for s in steps)
    final = dict(events)["answer_done"]["steps"]
    assert [(s["id"], s["state"]) for s in final] == [
        ("context", "skip"),
        ("model", "done"),
    ]
    assert final[-1]["text"].startswith("DeepSeek-Flash ")
    # The caption over the game: the question, one line of steps, the latest thought.
    assert (
        "thinking",
        "你：开局先造什么？\n没有对局数据 · 改问 DeepSeek-Flash…\n“用户问开局，我先看看首都周围的地形”",
    ) in hud.shown
    assert hud.shown[-1] == ("answer", "先造侦察兵。")


def test_deep_questions_go_to_the_strategist_with_an_acknowledgement(tmp_path):
    fast = _Router(["不该用快速模型。"])
    deep = _Router(["长期看走科技胜利。"])
    m = _mentor(fast, tmp_path, strategist=deep)
    asyncio.run(m.answer("详细分析一下我们的胜利路线"))
    assert deep.requests and not fast.requests
    assert m.parts.tts.spoken[0] == "好，我仔细想想。"


def test_barge_in_cancels_the_answer_and_silences_playback(tmp_path):
    router = _Router(
        ["第一句话。", "第二句话。", "第三句话。", "第四句话。"], delay=0.05
    )
    m = _mentor(router, tmp_path)

    async def go():
        task = asyncio.ensure_future(m.answer("说长一点"))
        m._answer_task = task
        await asyncio.sleep(0.08)
        m.interrupt()
        with pytest.raises(asyncio.CancelledError):
            await task
        return task

    asyncio.run(go())
    assert len(m.parts.tts.spoken) < 4
    assert not m.parts.player.busy
    assert m.trace_log.recent()[-1].get("cancelled") is True


def test_turn_briefing_speaks_once_and_stays_quiet_when_nothing_matters(
    tmp_path, monkeypatch
):
    from civ_mcp.mentor.brain import mentor as mentor_mod

    monkeypatch.setattr(mentor_mod, "TURN_BRIEFING_DELAY_S", 0)
    router = _Router([], complete_text="先把空闲的建造者派出去。")
    m = _mentor(router, tmp_path)
    asyncio.run(m.turn_briefing(20))
    asyncio.run(m.turn_briefing(20))
    assert m.parts.tts.spoken == ["先把空闲的建造者派出去。"]
    quiet = _mentor(_Router([], complete_text="无"), tmp_path)
    asyncio.run(quiet.turn_briefing(21))
    assert quiet.parts.tts.spoken == []


def test_war_declaration_is_announced_immediately(tmp_path):
    m = _mentor(_Router([]), tmp_path)
    m.store.players[3] = {"name": "老王", "civ": "希腊"}

    async def go():
        await m._on_events(
            [
                StoreEvent("war", {"from": 3, "to": 0}),
                StoreEvent("war", {"from": 3, "to": 5}),
            ]
        )
        await asyncio.gather(*list(m._background))

    asyncio.run(go())
    assert m.parts.tts.spoken == ["注意，老王（希腊）向你宣战了！"]


def test_in_game_panel_request_is_answered_from_the_data_it_refreshed(
    tmp_path, monkeypatch
):
    from civ_mcp.mentor.brain import mentor as mentor_mod
    from civ_mcp.mentor.game.store import Section

    monkeypatch.setattr(mentor_mod, "ANALYSIS_POLL_S", 0.01)
    fast = _Router(["不该用快速模型。"])
    deep = _Router(["先补宜居度，再造开拓者。"])
    events: list[tuple[str, dict]] = []
    m = _mentor(
        fast,
        tmp_path,
        strategist=deep,
        on_event=lambda kind, data: events.append((kind, data)),
    )
    store = m.store
    store.heartbeat_at = time.time()  # the mod is running
    asked_at = time.time()
    for name in mentor_mod.ANALYSIS_SECTIONS:
        store.sections[name] = Section(name, f"{name}：旧数据", 42, asked_at - 30)

    async def go():
        m._live = True
        await m._on_events([StoreEvent("analyze_request", {"turn": 42}, at=asked_at)])
        task = m._analysis
        assert task is not None and m.activity() == "answering"
        m.request_analysis(42, since=asked_at)  # a second click changes nothing
        assert m._analysis is task
        await asyncio.sleep(0.05)
        assert not deep.requests  # waiting for the mod to read the game again
        for name in mentor_mod.ANALYSIS_SECTIONS:
            store.sections[name] = Section(name, f"{name}：新数据", 42, time.time())
        await task

    asyncio.run(go())
    assert not fast.requests
    (req,) = deep.requests
    assert req.messages[-1].text == "分析一下第 42 回合的局势：这回合我该先做什么？"
    assert "新数据" in req.messages[-2].text and "旧数据" not in req.messages[-2].text
    question = next(data for kind, data in events if kind == "question")
    assert question["source"] == "game"
    assert m.parts.tts.spoken == ["好，我仔细想想。", "先补宜居度，再造开拓者。"]


def test_in_game_panel_request_does_not_wait_for_ever(tmp_path, monkeypatch):
    from civ_mcp.mentor.brain import mentor as mentor_mod

    monkeypatch.setattr(mentor_mod, "ANALYSIS_WAIT_S", 0.05)
    monkeypatch.setattr(mentor_mod, "ANALYSIS_POLL_S", 0.01)
    router = _Router(["先看看城市。"])
    m = _mentor(router, tmp_path)
    m.store.heartbeat_at = time.time()  # the mod runs but sends nothing new

    async def go():
        m.request_analysis(None, since=time.time())
        await m._analysis

    started = time.monotonic()
    asyncio.run(go())
    assert time.monotonic() - started < 2
    assert (
        router.requests[-1].messages[-1].text
        == "分析一下现在的局势：这回合我该先做什么？"
    )


def test_in_game_panel_request_is_ignored_while_the_player_talks(tmp_path):
    m = _mentor(_Router(["好。"]), tmp_path)
    m._recording = tr.UtteranceTrace("question")
    m.request_analysis(42)
    assert m._analysis is None
    m._recording = None
    m._mic_test = object()  # type: ignore[assignment]  # the microphone test runs
    m.request_analysis(42)
    assert m._analysis is None


def test_old_log_events_do_not_trigger_coaching(tmp_path):
    from civ_mcp.mentor.game.store import LogFeeds

    logs = tmp_path / "Logs"
    logs.mkdir()
    (logs / "Lua.log").write_text(
        'Civ6McpObserverV2: CIV6_MCP_OBS|2|1|ev|turn_begin|0|1/1|{"turn":5}\n',
        encoding="utf-8",
    )
    m = _mentor(_Router([]), tmp_path)
    m.feeds = LogFeeds(logs)
    spawned = []
    m._spawn = lambda coro: (spawned.append(coro), coro.close())  # type: ignore[method-assign]
    asyncio.run(m.poll_game_once())
    assert spawned == [] and m._live
    with open(logs / "Lua.log", "a", encoding="utf-8") as fh:
        fh.write('Civ6McpObserverV2: CIV6_MCP_OBS|2|2|ev|turn_begin|0|1/1|{"turn":6}\n')
    asyncio.run(m.poll_game_once())
    assert len(spawned) == 1


def test_trace_summary_reports_stage_latencies():
    t = tr.UtteranceTrace("question")
    t.mark(tr.KEY_UP, at=1.0)
    t.mark(tr.STT_DONE, at=1.2)
    t.mark(tr.LLM_REQUEST, at=1.3)
    t.mark(tr.LLM_FIRST_TOKEN, at=1.6)
    t.mark(tr.FIRST_CLAUSE, at=1.7)
    t.mark(tr.TTS_FIRST_AUDIO, at=2.0)
    t.mark(tr.PLAYBACK_START, at=2.05)
    s = t.summary()
    assert (
        s["stt_ms"] == 200.0
        and s["llm_first_token_ms"] == 300.0
        and s["to_audio_ms"] == 1050.0
    )
