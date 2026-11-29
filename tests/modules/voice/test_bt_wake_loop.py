from __future__ import annotations

import json
from pathlib import Path

from services.voice import bt_wake_loop as bwl


def test_split_wake_exact_and_homophones():
    assert bwl.split_wake("贾维斯，现在几点了？") == (True, "现在几点了？")
    assert bwl.split_wake("嘿，佳维斯 帮我查一下日程") == (True, "帮我查一下日程")
    assert bwl.split_wake("你好加维斯！") == (True, "")
    assert bwl.split_wake("Hey Jarvis, open the browser") == (True, "open the browser")
    assert bwl.split_wake("小贾，记一下明天开会") == (True, "记一下明天开会")


def test_split_wake_rejects_ambient_noise_and_mid_sentence_mentions():
    assert bwl.split_wake("嗯。") == (False, "嗯。")
    assert bwl.split_wake("是的，我觉得可以。") == (False, "是的，我觉得可以。")
    # Mid-sentence mention from TV/chatter must NOT wake Jarvis
    woke, _ = bwl.split_wake("刚才电影钢铁侠里面提到了贾维斯这个管家")
    assert woke is False


def test_sleep_mode_uses_local_asr_zero_cloud_calls():
    local_calls: list[bytes] = []
    cloud_calls: list[bytes] = []

    def fake_local(pcm: bytes, sr: int) -> str:
        local_calls.append(pcm)
        return "嗯。"

    def fake_cloud(pcm: bytes, sr: int) -> str:
        cloud_calls.append(pcm)
        return "should not be called"

    tx = bwl.WakeTranscriber(mode="local", local_fn=fake_local, cloud_fn=fake_cloud)
    heard = tx.transcribe_for_wake(b"\x01\x02" * 8000, 16000)
    woke, _ = bwl.split_wake(heard)
    assert woke is False
    assert len(local_calls) == 1
    assert len(cloud_calls) == 0


def test_after_wake_refines_command_via_cloud_when_enabled(monkeypatch):
    monkeypatch.setattr(bwl, "REFINE_COMMAND_CLOUD", True)
    cloud_calls = 0

    def fake_cloud(pcm: bytes, sr: int) -> str:
        nonlocal cloud_calls
        cloud_calls += 1
        return "贾维斯，把明天的项目复盘记到日程里"

    tx = bwl.WakeTranscriber(
        mode="local",
        local_fn=lambda pcm, sr: "佳维斯，把明天的项目付盘记到日程里",
        cloud_fn=fake_cloud,
    )
    heard = tx.transcribe_for_wake(b"\x01\x02" * 8000, 16000)
    woke, cmd = bwl.split_wake(heard)
    assert woke is True
    refined = tx.refine_after_wake(b"\x01\x02" * 8000, cmd, 16000)
    assert refined == "把明天的项目复盘记到日程里"
    assert cloud_calls == 1


def test_write_state_snapshot_publishes_clean_json(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(bwl, "RUN_DIR", tmp_path)
    monkeypatch.setattr(bwl, "STATE_FILE", tmp_path / "bt-wake-state.json")
    bwl.write_state_snapshot(loop_state="idle", muted=False, peak=600, heard="嗯。", woke=False)
    data = json.loads((tmp_path / "bt-wake-state.json").read_text(encoding="utf-8"))
    assert data["state"] == "idle"
    assert data["muted"] is False
    assert data["woke"] is False
    assert data["heard"] == "嗯。"
