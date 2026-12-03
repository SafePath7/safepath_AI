"""같은 세션 요청이 겹칠 때: 앞 요청이 소리 분석 중이면 뒤 요청은 소리 분석을 건너뛰고 움직임만 본다."""

import asyncio
import os
import threading
import time

os.environ["AI_LOAD_MODELS"] = "0"

import numpy as np  # noqa: E402
import pytest  # noqa: E402

from app import config, main  # noqa: E402
from app.detectors import audio_detector  # noqa: E402
from tests.test_motion import REAL_FALL_WITH_FREE_FALL, make, still  # noqa: E402

WAVE = np.zeros(16000 * 3, dtype=np.float32)
FALL = make(still(1) + REAL_FALL_WITH_FREE_FALL + still(0.5))  # 워치 실측 낙상


@pytest.fixture
def slow_model(monkeypatch):
    """소리 분석이 release.set() 전까지 끝나지 않는 가짜 모델."""
    release, started, calls = threading.Event(), threading.Event(), []

    def fake_analyze_clip(models, waveform, profile, profile_status, session_id, motion, route):
        calls.append(session_id)
        started.set()
        release.wait(5)
        return audio_detector.analyze_motion_only(motion, route)

    monkeypatch.setattr(main, "models", {"whisper": object()})
    monkeypatch.setattr(audio_detector, "analyze_clip", fake_analyze_clip)
    monkeypatch.setattr(config, "BACKEND_URL", None)
    monkeypatch.setattr(config, "SKIP_WHEN_BUSY", True)
    main.analyzing.clear()
    yield release, started, calls
    release.set()
    main.analyzing.clear()


def meta(session_id, seq):
    return {"session_id": session_id, "seq": seq, "captured_at": None}


async def run(session_id, seq, motion=None):
    return await main.run_analysis(WAVE, 3.0, "test", 0, meta(session_id, seq), time.perf_counter(), None, None, motion)


async def overlap(release, started, second):
    first = asyncio.create_task(run("s1", 1))
    await asyncio.to_thread(started.wait, 5)
    out = await second
    release.set()
    return await first, out


def test_second_request_skips_sound_while_first_is_running(slow_model):
    release, started, calls = slow_model
    first, second = asyncio.run(overlap(release, started, run("s1", 2)))
    assert first["skipped"] is None
    assert second["skipped"] == "busy"
    assert second["whisper"]["status"] == "skipped"
    assert calls == ["s1"]  # 소리 분석은 한 번만
    assert main.analyzing == {}


def test_skipped_request_still_detects_motion(slow_model):
    release, started, _ = slow_model
    _, second = asyncio.run(overlap(release, started, run("s1", 2, FALL)))
    assert second["skipped"] == "busy"
    assert second["is_danger"] is True
    assert second["risk_type"] == "fall"


def test_other_sessions_are_not_skipped(slow_model):
    release, started, calls = slow_model

    async def both():
        first = asyncio.create_task(run("s1", 1))
        await asyncio.to_thread(started.wait, 5)
        other = asyncio.create_task(run("s2", 1))
        await asyncio.sleep(0.2)
        release.set()
        return await first, await other

    first, other = asyncio.run(both())
    assert first["skipped"] is None and other["skipped"] is None
    assert sorted(calls) == ["s1", "s2"]


def test_next_request_after_finish_is_analyzed(slow_model):
    release, _, calls = slow_model
    release.set()

    async def seq():
        return await run("s1", 1), await run("s1", 2)

    a, b = asyncio.run(seq())
    assert a["skipped"] is None and b["skipped"] is None
    assert calls == ["s1", "s1"]


def test_stuck_analysis_is_ignored_after_busy_max(slow_model, monkeypatch):
    main.analyzing["s1"] = time.monotonic() - 120
    monkeypatch.setattr(config, "BUSY_MAX_SEC", 60)
    assert main.busy("s1") is False
    main.analyzing["s1"] = time.monotonic()
    assert main.busy("s1") is True
    monkeypatch.setattr(config, "SKIP_WHEN_BUSY", False)
    assert main.busy("s1") is False
    assert main.busy(None) is False
