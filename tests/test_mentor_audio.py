"""Talking states, following Windows' sound devices, missing packages, caption teardown.

No test opens a microphone or a speaker: PortAudio, Core Audio and uv are
replaced by fakes. The caption test starts the real (invisible, click-through)
window in a child process and never shows text.
"""

from __future__ import annotations

import argparse
import array
import asyncio
import json
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from civ_mcp.mentor import app, checks, deps
from civ_mcp.mentor import config as mc
from civ_mcp.mentor import trace as tr
from civ_mcp.mentor.audio import devices
from civ_mcp.mentor.audio.hotkey import parse_combo
from civ_mcp.mentor.audio.mic import (
    SILENCE_RMS,
    SPEECH_BLOCKS,
    MicRecorder,
    SegmentBuffer,
    db,
    mic_test_verdict,
)
from civ_mcp.mentor.audio.player import AudioPlayer
from civ_mcp.mentor.brain import mentor as mentor_mod
from civ_mcp.mentor.brain.mentor import Mentor, MentorParts
from civ_mcp.mentor.engine import EventWriter, warm_stt
from civ_mcp.mentor.game.briefing import BriefingBuilder
from civ_mcp.mentor.game.store import GameStore
from civ_mcp.mentor.stt.base import FallbackSTT


def block(amplitude: int, samples: int = 320) -> bytes:
    """20 ms at 16 kHz whose level (RMS) is amplitude / 32768."""
    return array.array("h", [amplitude, -amplitude] * (samples // 2)).tobytes()


# ---------------------------------------------------------------------------
# The level detector: key down vs. someone talking
# ---------------------------------------------------------------------------


def test_voice_detector_tells_key_down_from_talking():
    buf = SegmentBuffer()
    for _ in range(50):
        buf.push(block(60))  # a quiet room, about -55 dBFS
    buf.begin()
    for _ in range(10):
        buf.push(block(60))
    assert not buf.voiced
    for _ in range(SPEECH_BLOCKS - 1):
        buf.push(block(3000))  # a voice, not long enough yet
    assert not buf.voiced
    buf.push(block(3000))
    assert buf.voiced
    buf.push(block(60))  # a pause between words does not undo it
    assert buf.voiced
    buf.end()
    assert buf.voiced  # still readable once the key is up
    buf.begin()
    assert not buf.voiced  # the next recording starts over


def test_key_clicks_are_not_a_voice():
    buf = SegmentBuffer()
    buf.begin()
    for amp in (8000, 8000, 50, 50, 8000, 50, 8000, 8000, 50):
        buf.push(block(amp))  # never more than two loud blocks in a row
    assert not buf.voiced


def test_noisy_background_needs_a_louder_voice():
    buf = SegmentBuffer()
    for _ in range(400):
        buf.push(block(600))  # fan noise, about -35 dBFS
    assert buf.speech_threshold() > 2 * 600 / 32768
    buf.begin()
    for _ in range(10):
        buf.push(block(700))  # hardly above the noise
    assert not buf.voiced
    for _ in range(SPEECH_BLOCKS):
        buf.push(block(6000))
    assert buf.voiced


def test_silence_is_known_and_preroll_counts():
    buf = SegmentBuffer(preroll_ms=300)
    for _ in range(20):
        buf.push(block(0))
    buf.begin()
    for _ in range(30):
        buf.push(block(10))
    buf.end()
    assert buf.peak_rms < SILENCE_RMS and not buf.voiced
    buf.push(block(2000))  # talking just before the next press is in the pre-roll
    buf.begin()
    buf.end()
    assert buf.peak_rms >= SILENCE_RMS


# ---------------------------------------------------------------------------
# The mentor's push-to-talk states
# ---------------------------------------------------------------------------


class _Mic:
    def __init__(self, *, voiced=False, silent=False, pcm=b"\x10\x00" * 16000):
        self.voiced = voiced
        self.silent = silent
        self.pcm = pcm
        self.segments = 0

    def begin_segment(self):
        self.segments += 1

    def end_segment(self):
        return self.pcm


class _STT:
    name = "fake"

    def __init__(self, text=""):
        self.text = text
        self.calls = 0

    async def transcribe(self, pcm, rate):
        self.calls += 1
        return self.text


class _Hud:
    def __init__(self):
        self.shown = []

    def show(self, state, text=""):
        self.shown.append((state, text))

    def suspend(self, hidden):
        pass

    def close(self):
        pass


def _mentor(tmp_path, *, mic=None, stt=None, devices=None):
    cfg = mc.MentorConfig()
    cfg.data_dir = tmp_path
    store = GameStore(local_player=0)
    briefing = BriefingBuilder(store)

    async def no_external():  # never this PC's real game logs and saves
        return ""

    briefing.external_briefing = no_external  # type: ignore[method-assign]
    events: list[tuple[str, dict]] = []
    m = Mentor(
        cfg,
        MentorParts(stt=stt, mic=mic, devices=devices),
        store=store,
        briefing=briefing,
        hud=_Hud(),
        trace_log=tr.TraceLog(tmp_path / "trace.jsonl"),
        on_event=lambda kind, data: events.append((kind, data)),
    )
    return m, events


def test_key_down_and_talking_are_two_states(tmp_path):
    mic = _Mic()
    m, events = _mentor(tmp_path, mic=mic, stt=_STT("下一步造什么"))
    answered = []

    async def fake_answer(text, trace=None, **kwargs):
        answered.append(text)

    m.answer = fake_answer  # type: ignore[method-assign]

    async def go():
        m.ptt_down()
        assert m.activity() == "listening"
        await asyncio.sleep(0.1)
        assert [kind for kind, _ in events] == ["listening"]  # nobody talks yet
        mic.voiced = True
        await asyncio.sleep(0.1)
        assert m.activity() == "hearing"
        m.ptt_up()
        # Released: thinking starts at once, before recognition has finished.
        assert m.hud.shown[-1] == ("thinking", "思考中……\n识别语音…")
        assert m.activity() == "answering"
        await m._answer_task

    asyncio.run(go())
    kinds = [kind for kind, _ in events]
    assert kinds == ["listening", "hearing", "recognizing", "step", "step"]
    assert events[2][1]["voiced"] is True
    assert events[3][1]["steps"] == [{"id": "stt", "text": "识别语音", "state": "run"}]
    (stt_done,) = events[4][1]["steps"]
    assert stt_done["state"] == "done" and stt_done["text"].startswith("识别 ")
    assert [state for state, _ in m.hud.shown][:3] == [
        "listening",
        "hearing",
        "thinking",
    ]
    assert m.hud.shown[0][1] == "请说话……" and m.hud.shown[1][1] == "正在听你说……"
    assert answered == ["下一步造什么"]


def test_silence_is_not_sent_to_recognition(tmp_path):
    stt = _STT("谢谢观看")  # what cloud recognisers make of silence
    m, events = _mentor(tmp_path, mic=_Mic(silent=True), stt=stt)

    async def go():
        m.ptt_down()
        m.ptt_up()

    asyncio.run(go())
    assert stt.calls == 0
    assert events[-1] == ("idle", {"reason": "no_voice"})
    assert m.hud.shown[-1] == ("idle", "（没听到声音）")


@pytest.mark.parametrize(
    ("voiced", "reason"), [(True, "nothing_heard"), (False, "no_voice")]
)
def test_empty_recognition_says_why(tmp_path, voiced, reason):
    m, events = _mentor(tmp_path, mic=_Mic(voiced=voiced), stt=_STT(""))

    async def go():
        m.ptt_down()
        m.ptt_up()
        await m._answer_task

    asyncio.run(go())
    assert events[-1] == ("idle", {"reason": reason})


def test_key_without_a_microphone_says_why(tmp_path):
    no_mic = SimpleNamespace(
        errors={"input": "缺少 Python 组件 sounddevice", "output": ""}
    )
    m, events = _mentor(tmp_path, devices=no_mic)
    m.ptt_down()
    m.ptt_up()
    assert events == [
        ("error", {"text": "没有可用的麦克风：缺少 Python 组件 sounddevice"})
    ]
    assert m.hud.shown == [("error", "没有可用的麦克风")]


def test_second_press_keeps_the_recording(tmp_path):
    mic = _Mic()
    m, events = _mentor(tmp_path, mic=mic, stt=_STT(""))

    async def go():
        m.ptt_down()
        m.ptt_down()  # the panel's button and the game key at once
        m.ptt_up()
        await m._answer_task

    asyncio.run(go())
    assert mic.segments == 1
    assert [kind for kind, _ in events].count("listening") == 1


def test_talk_key_is_watched_even_without_a_microphone(tmp_path):
    no_mic = SimpleNamespace(
        errors={"input": "没有接麦克风", "output": ""}, follows_system=False
    )
    m, events = _mentor(tmp_path, devices=no_mic)
    held: set[int] = set()

    async def go():
        task = asyncio.ensure_future(
            m.run(hotkeys=["f8"], key_down=lambda vk: vk in held)
        )
        await asyncio.sleep(0.05)
        held.add(parse_combo("f8")[0])
        await asyncio.sleep(0.15)
        m.stop()
        await task

    asyncio.run(go())
    assert ("error", {"text": "没有可用的麦克风：没有接麦克风"}) in events


# ---------------------------------------------------------------------------
# Microphone test while the mentor runs (its own microphone and recogniser)
# ---------------------------------------------------------------------------


class _TestMic(_Mic):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.level = self.peak = 0.1  # -20 dBFS: someone talking
        self.threshold, self.noise_floor = 0.02, 0.002
        self.ended = 0

    def end_segment(self):
        self.ended += 1
        return self.pcm


class _LocalSTT(_STT):
    name = "sensevoice"
    local = True


class _CloudSTT(_STT):
    name = "openai"
    local = False


@pytest.fixture
def quick_mic_test(monkeypatch):
    monkeypatch.setattr(mentor_mod, "MIC_TEST_TICK_S", 0.01)


def _run_mic_test(m, seconds=1.0):
    async def go():
        m.start_mic_test(seconds)
        assert m.activity() == "mic_test"
        await m._mic_test

    asyncio.run(go())
    assert m.activity() == "idle"


def test_mic_test_hears_and_recognises_on_this_pc_only(tmp_path, quick_mic_test):
    mic = _TestMic(voiced=True)
    cloud, local = _CloudSTT("云端不该听到"), _LocalSTT(" 下一步造什么 ")
    m, events = _mentor(tmp_path, mic=mic, stt=FallbackSTT([cloud, local]))
    _run_mic_test(m)

    assert cloud.calls == 0 and local.calls == 1  # the recording never leaves this PC
    assert mic.segments == 1 and mic.ended == 1
    kinds = [kind for kind, _ in events]
    assert kinds[0] == "mic_test" and kinds[-2:] == ["mic_test", "mic_test_done"]
    assert events[0][1] == {
        "phase": "recording",
        "seconds": 1.0,
        "device": "",
        "threshold_db": -34.0,
        "noise_db": -54.0,
    }
    levels = [data for kind, data in events if kind == "mic_level"]
    assert len(levels) >= 5 and levels[0]["db"] == -20.0 and levels[0]["voiced"] is True
    assert levels[0]["left"] > levels[-1]["left"]
    assert events[-2][1] == {"phase": "recognizing"}
    done = events[-1][1]
    assert done["ok"] is True and done["source"] == "engine"
    assert (done["text"], done["stt"], done["status"]) == (
        "下一步造什么",
        "sensevoice",
        "ok",
    )
    assert done["verdict"] == "麦克风正常，导师能听清你说的话。"
    assert (done["peak_db"], done["voiced"], done["silent"]) == (-20.0, True, False)


def test_mic_test_without_a_local_recogniser_only_measures(tmp_path, quick_mic_test):
    cloud = _CloudSTT("云端不该听到")
    m, events = _mentor(tmp_path, mic=_TestMic(voiced=True), stt=cloud)
    _run_mic_test(m)
    done = events[-1][1]
    assert cloud.calls == 0 and done["text"] is None and done["status"] == "ok"
    assert "没有本地识别模型" in done["verdict"]
    assert ("mic_test", {"phase": "recognizing"}) not in events


def test_silent_microphone_fails_the_test_without_recognition(tmp_path, quick_mic_test):
    mic = _TestMic(silent=True)
    mic.level = mic.peak = 0.0
    local = _LocalSTT("谢谢观看")
    m, events = _mentor(tmp_path, mic=mic, stt=local)
    _run_mic_test(m)
    done = events[-1][1]
    assert local.calls == 0
    assert (done["status"], done["silent"], done["text"]) == ("fail", True, None)
    assert done["peak_db"] == -90.0 and done["verdict"].startswith("没录到声音")


def test_talk_key_cancels_the_mic_test(tmp_path, quick_mic_test):
    mic = _TestMic()
    local = _LocalSTT("不该识别")
    m, events = _mentor(tmp_path, mic=mic, stt=local)

    async def go():
        m.start_mic_test(4)
        test = m._mic_test
        await asyncio.sleep(0.05)
        m.ptt_down()
        assert m.activity() == "listening"
        await asyncio.sleep(0.05)
        assert test.cancelled()
        m.start_mic_test(4)  # refused while the key is held
        m.ptt_up()
        await m._answer_task

    asyncio.run(go())
    assert local.calls == 1  # the question, not the test
    assert mic.segments == 2 and mic.ended == 2  # the test's recording was dropped
    done = [data for kind, data in events if kind == "mic_test_done"]
    assert done == [
        {"ok": False, "cancelled": True, "error": "按了说话键，测试已取消"},
        {"ok": False, "error": "正在录音，稍后再试"},
    ]
    kinds = [kind for kind, _ in events]
    assert kinds.index("mic_test_done") < kinds.index("listening")


def test_mic_test_without_a_microphone_says_why(tmp_path):
    no_mic = SimpleNamespace(errors={"input": "没有接麦克风", "output": ""})
    m, events = _mentor(tmp_path, devices=no_mic)
    m.start_mic_test()
    assert events == [
        ("mic_test_done", {"ok": False, "error": "没有可用的麦克风：没有接麦克风"})
    ]
    assert m.activity() == "idle"


@pytest.mark.parametrize(
    ("result", "status", "words"),
    [
        ({"silent": True, "voiced": False, "text": None}, "fail", "没录到声音"),
        ({"silent": False, "voiced": False, "text": "嗯"}, "warn", "太小"),
        ({"silent": False, "voiced": True, "text": None}, "ok", "没有本地识别模型"),
        (
            {"silent": False, "voiced": True, "text": None, "stt_error": "boom"},
            "ok",
            "本地识别出错",
        ),
        ({"silent": False, "voiced": True, "text": ""}, "warn", "没识别出字"),
        ({"silent": False, "voiced": True, "text": "造开拓者"}, "ok", "能听清"),
    ],
)
def test_mic_test_verdicts(result, status, words):
    verdict = mic_test_verdict(result)
    assert verdict["status"] == status and words in verdict["verdict"]


def test_levels_are_in_dbfs():
    assert (db(1.0), db(0.1), db(0.0), db(-1.0)) == (0.0, -20.0, -90.0, -90.0)


# ---------------------------------------------------------------------------
# Following Windows' default devices
# ---------------------------------------------------------------------------


class _FollowingDevices:
    def __init__(self, changes):
        self.changes = list(changes)
        self.reopened = 0
        self.follows_system = True
        self.errors = {"input": "", "output": ""}

    def changed(self):
        return self.changes.pop(0) if self.changes else False

    def reopen(self, mic, player):
        self.reopened += 1
        return mic, player, []

    def describe(self, mic, player):
        return {"input": "耳机麦克风", "output": "耳机", "input_follows": True}


def test_device_change_waits_until_the_key_is_released(tmp_path):
    dev = _FollowingDevices([True])
    m, events = _mentor(tmp_path, mic=_Mic(voiced=True), stt=_STT(""), devices=dev)

    async def go():
        m.ptt_down()
        pending = await m.check_devices_once()
        assert pending and dev.reopened == 0  # not while recording
        m.ptt_up()
        pending = await m.check_devices_once(pending)
        assert not pending and dev.reopened == 1
        assert not await m.check_devices_once() and dev.reopened == 1
        await m._answer_task

    asyncio.run(go())
    found = [data for kind, data in events if kind == "devices"]
    assert found == [
        {"input": "耳机麦克风", "output": "耳机", "input_follows": True, "notes": []}
    ]


@pytest.fixture
def fake_streams(monkeypatch):
    """AudioPlayer / MicRecorder without PortAudio; returns what was opened."""
    opened: list[tuple[str, object]] = []
    monkeypatch.setattr(
        AudioPlayer, "start", lambda self: opened.append(("player", self.device))
    )
    monkeypatch.setattr(AudioPlayer, "close", lambda self: None)
    monkeypatch.setattr(
        MicRecorder, "start", lambda self: opened.append(("mic", self.device))
    )
    monkeypatch.setattr(MicRecorder, "close", lambda self: None)
    monkeypatch.setattr(devices, "pick_device", lambda name, kind: (None, ""))
    return opened


def test_reopen_keeps_the_objects_and_the_speech_in_the_queue(
    fake_streams, monkeypatch
):
    names = {"input": "麦克风 (Realtek)", "output": "扬声器 (Realtek)"}
    monkeypatch.setattr(devices, "device_name", lambda index, kind: names[kind])
    seen = [("in-1", "out-1")]
    restarts: list[int] = []
    audio = app.AudioDevices(
        mc.MentorConfig(), probe=lambda: seen[-1], restart=lambda: restarts.append(1)
    )
    assert audio.follows_system
    mic, player, notes = audio.open(None, None)
    assert notes == [] and fake_streams == [("player", None), ("mic", None)]
    player.enqueue(b"\x01\x00" * 100)
    assert not audio.changed()
    seen.append(("in-1", "out-2"))  # headphones plugged in
    names["output"] = "耳机 (USB)"
    assert audio.changed() and not audio.changed()
    mic2, player2, notes = audio.reopen(mic, player)
    assert mic2 is mic and player2 is player and restarts == [1] and notes == []
    assert player.busy  # the sentence carries on, on the new device
    assert audio.describe(mic2, player2)["output"] == "耳机 (USB)"


def test_a_speaker_that_cannot_reopen_drops_its_queue(fake_streams, monkeypatch):
    monkeypatch.setattr(devices, "device_name", lambda index, kind: "设备")
    audio = app.AudioDevices(
        mc.MentorConfig(), probe=lambda: None, restart=lambda: None
    )
    mic, player, _ = audio.open(None, None)
    player.enqueue(b"\x01\x00" * 100)

    def unplugged(self):
        raise OSError("device unplugged")

    monkeypatch.setattr(AudioPlayer, "start", unplugged)
    mic2, player2, notes = audio.reopen(mic, player)
    assert mic2 is mic and player2 is None
    assert player.failed and not player.busy  # nothing waits on a dead stream
    player.enqueue(b"\x01\x00" * 100)
    assert not player.busy
    assert notes == ["打不开扬声器：device unplugged"]
    info = audio.describe(mic2, player2)
    assert info["output"] == "" and info["output_error"] == "device unplugged"


def test_missing_sounddevice_is_explained(monkeypatch):
    def no_sounddevice(self):
        raise ModuleNotFoundError("No module named 'sounddevice'", name="sounddevice")

    monkeypatch.setattr(AudioPlayer, "start", no_sounddevice)
    monkeypatch.setattr(MicRecorder, "start", no_sounddevice)
    monkeypatch.setattr(devices, "pick_device", lambda name, kind: (None, ""))
    audio = app.AudioDevices(
        mc.MentorConfig(), probe=lambda: None, restart=lambda: None
    )
    mic, player, notes = audio.open(None, None)
    assert mic is None and player is None and len(notes) == 2
    assert all("sounddevice" in n and "安装组件" in n for n in notes)
    assert "sounddevice" in audio.errors["input"]


def test_pinned_device_that_is_gone_falls_back_to_the_default(monkeypatch):
    def not_there(name, kind):
        raise ValueError(f"No {kind} device matching {name!r}")

    monkeypatch.setattr(devices, "resolve_device", not_there)
    assert devices.pick_device("", "input") == (None, "")
    index, note = devices.pick_device("USB 麦克风", "input")
    assert index is None and "USB 麦克风" in note and "系统默认" in note


def test_core_audio_answers_or_says_it_cannot():
    found = devices.default_endpoints()
    if sys.platform != "win32":
        assert found is None and devices.default_ids() is None
        return
    assert found is not None and set(found) == {"input", "output"}
    ids = devices.default_ids()
    assert ids == (found["input"].id, found["output"].id)


# ---------------------------------------------------------------------------
# Speech recognition start-up, missing packages, checks
# ---------------------------------------------------------------------------


class _Engine:
    def __init__(self, name, error=None):
        self.name = name
        self.error = error

    def warmup(self):
        if self.error is not None:
            raise self.error

    async def transcribe(self, pcm, rate):
        return ""


def _no_sherpa():
    return ModuleNotFoundError("No module named 'sherpa_onnx'", name="sherpa_onnx")


def test_warmup_keeps_partial_failures_and_raises_when_nothing_loads():
    stt = FallbackSTT([_Engine("sensevoice", _no_sherpa()), _Engine("openai:x")])
    stt.warmup()
    assert list(stt.warmup_errors) == ["sensevoice"]
    alone = FallbackSTT([_Engine("sensevoice", FileNotFoundError("no model"))])
    with pytest.raises(FileNotFoundError):
        alone.warmup()


def test_engine_says_ready_only_for_recognisers_that_loaded():
    lines: list[str] = []
    writer = EventWriter(lines.append)
    asyncio.run(warm_stt(FallbackSTT([_Engine("sensevoice", _no_sherpa())]), writer))
    events = [json.loads(line) for line in lines]
    assert [e["type"] for e in events] == ["error"]
    assert "sherpa-onnx" in events[0]["text"] and "就绪" not in events[0]["text"]

    lines.clear()
    stt = FallbackSTT([_Engine("sensevoice", _no_sherpa()), _Engine("openai:x")])
    asyncio.run(warm_stt(stt, writer))
    events = [json.loads(line) for line in lines]
    assert events[0]["level"] == "warning" and "sensevoice" in events[0]["text"]
    assert events[-1]["text"].startswith("语音识别已就绪：openai:x")


def test_explain_names_the_missing_package(monkeypatch):
    text = deps.explain(_no_sherpa())
    assert "sherpa-onnx" in text and "CivMentor.bat" in text
    assert deps.explain(ValueError("别的错误")) == "别的错误"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert "重新解压" in deps.explain(_no_sherpa())


def test_components_check_offers_the_installer(monkeypatch):
    monkeypatch.setattr(
        deps, "has_module", lambda name: name not in ("sounddevice", "sherpa_onnx")
    )
    monkeypatch.setattr(deps, "install_command", lambda: (["uv", "sync"], Path(".")))
    check = checks.deps_check()
    assert check is not None and check.status == "fail"
    assert check.fix == checks.FIX_INSTALL_DEPS
    assert "sounddevice" in check.title and "sherpa-onnx" in check.title
    assert "麦克风和扬声器" in check.detail and "本地语音识别" in check.detail
    monkeypatch.setattr(deps, "has_module", lambda name: True)
    assert checks.deps_check() is None


def test_install_runs_uv_sync_for_this_source_folder(monkeypatch, tmp_path):
    root = tmp_path / "repo"
    (root / ".venv").mkdir(parents=True)
    monkeypatch.setattr(deps, "source_root", lambda: root)
    monkeypatch.setattr(deps.shutil, "which", lambda name: "C:/tools/uv.exe")
    monkeypatch.setattr(deps.sys, "prefix", str(root / ".venv"))
    monkeypatch.setattr(deps, "missing_modules", list)
    calls = []

    class _Proc:
        def __init__(self, argv, **kwargs):
            calls.append((argv, kwargs["cwd"]))
            self.stdout = iter(["Resolved 216 packages\n", " + sounddevice==0.5.1\n"])

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(deps.subprocess, "Popen", _Proc)
    seen: list[str] = []
    assert deps.install(lambda message, fraction: seen.append(message)) == []
    assert calls == [(["C:/tools/uv.exe", *deps.UV_SYNC_ARGS], str(root))]
    assert "+ sounddevice==0.5.1" in seen and "--inexact" in deps.UV_SYNC_ARGS

    monkeypatch.setattr(deps.sys, "prefix", str(tmp_path / "another-venv"))
    with pytest.raises(RuntimeError, match="CivMentor.bat"):
        deps.install(lambda *a: None)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    with pytest.raises(RuntimeError, match="重新解压"):
        deps.install(lambda *a: None)


def test_audio_checks_follow_windows_without_nagging(monkeypatch):
    monkeypatch.setattr(devices, "sync_portaudio", lambda: False)
    monkeypatch.setattr(devices, "pick_device", lambda name, kind: (None, ""))
    remote = {
        "input": "麦克风 (ToDesk Virtual Audio)",
        "output": "扬声器 (ToDesk Virtual Audio)",
    }
    monkeypatch.setattr(devices, "device_name", lambda index, kind: remote[kind])
    got = checks.audio_checks(mc.MentorConfig())
    assert [(c.key, c.status, c.fix) for c in got] == [
        ("audio:input", "ok", ""),
        ("audio:output", "ok", ""),
    ]
    assert all("跟随 Windows" in c.detail for c in got)

    monkeypatch.setattr(
        devices, "device_name", lambda index, kind: "" if kind == "output" else "麦克风"
    )
    got = checks.audio_checks(mc.MentorConfig())
    assert got[1].status == "fail" and got[1].fix == checks.FIX_SOUND_SETTINGS

    cfg = mc.MentorConfig()
    cfg.audio.input_device = "USB 麦克风"
    monkeypatch.setattr(
        devices,
        "pick_device",
        lambda name, kind: (
            (None, "设置里的麦克风“USB 麦克风”找不到，改用系统默认设备")
            if name
            else (None, "")
        ),
    )
    monkeypatch.setattr(devices, "device_name", lambda index, kind: "默认设备")
    got = checks.audio_checks(cfg)
    assert got[0].status == "warn" and got[0].fix == checks.FIX_PICK_AUDIO


def test_engine_command_skips_interpreter_teardown(monkeypatch):
    from civ_mcp.mentor import cli, engine

    monkeypatch.setattr(engine, "run_engine", lambda *a, **k: 3)
    monkeypatch.setattr(cli.logging, "shutdown", lambda: None)
    exits: list[int] = []
    monkeypatch.setattr(cli.os, "_exit", exits.append)
    cli.cmd_engine(argparse.Namespace(config=None, verbose=False, no_audio=True))
    assert exits == [3]


# ---------------------------------------------------------------------------
# The caption window
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    sys.platform != "win32", reason="the caption window is Windows-only"
)
def test_caption_window_closes_without_killing_the_process():
    pytest.importorskip("tkinter")
    script = textwrap.dedent(
        """
        import gc
        from civ_mcp.mentor.hud.overlay import Overlay

        hud = Overlay()
        assert hud.start(), hud.error
        hud.close()
        assert not hud._thread.is_alive()
        gc.collect()  # Tk used to be freed here, on the wrong thread: Tcl aborted
        print("ok")
        """
    )
    out = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "Tcl_AsyncDelete" not in out.stderr
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "ok"
