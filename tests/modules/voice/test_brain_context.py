"""P01 caller wiring: voice Brain opts into restart-durable session history.

Backward compatible: the flag is added but the in-process rolling window is still
sent, so an older run owner that ignores the flag keeps working; a new owner
rebuilds from the session store. No live gateway: _req is recorded.
"""
from __future__ import annotations

from services.voice.brain import SESSION_ID, Brain


class RecordingBrain(Brain):
    def __init__(self):
        super().__init__("http://gateway", "tok")
        self.sent = []

    def _req(self, method, path, body=None, extra_headers=None, timeout=30):
        self.sent.append((method, path, body))
        return 202, {"run_id": body["run_id"]}


def test_create_run_sets_session_history_flag():
    brain = RecordingBrain()
    brain.create_run("你好")
    spec = brain.sent[0][2]
    assert spec["feature_flags"]["context.session_history"] is True
    assert spec["session_id"] == SESSION_ID
    assert spec["messages"][0]["role"] == "system"
    assert spec["messages"][-1] == {"role": "user", "content": "你好"}


def test_history_fallback_preserved_for_old_owner():
    brain = RecordingBrain()
    brain.remember("之前的问题", "之前的回复")
    brain.create_run("新问题")
    spec = brain.sent[0][2]
    contents = [m["content"] for m in spec["messages"]]
    # The rolling window is still sent (fallback for an older run owner)...
    assert "之前的问题" in contents
    assert "新问题" in contents
    # ...while the flag lets a new owner use the durable session store instead.
    assert spec["feature_flags"]["context.session_history"] is True
