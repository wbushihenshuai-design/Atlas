"""Voice state machine (Jarvis HUD pattern): idle/listening/thinking/speaking.

Legal edges = the Jarvis animation cycle plus the recovery edges service.py
already uses (thinking→listening on empty transcript / failed run,
speaking→listening on barge-in / playback end, any active state→idle on stop).
Illegal transitions raise structured VoiceError and never move the machine.
The LEGAL set below is hand-written from the spec, not read from the module's
transition table.
"""
from __future__ import annotations

import pytest

from services.voice.pipeline import VoiceError, VoiceState, VoiceStateMachine

# Independent spec literal: the (from, to) pairs that must be legal.
LEGAL = {
    ("idle", "listening"),
    ("listening", "thinking"),
    ("listening", "idle"),
    ("thinking", "speaking"),
    ("thinking", "listening"),
    ("thinking", "idle"),
    ("speaking", "listening"),
    ("speaking", "idle"),
}
STATES = ("idle", "listening", "thinking", "speaking")
# Legal paths from idle, used to position the machine for each matrix pair.
PATHS = {
    "idle": (),
    "listening": ("listening",),
    "thinking": ("listening", "thinking"),
    "speaking": ("listening", "thinking", "speaking"),
}


def _machine_in(state: str) -> VoiceStateMachine:
    m = VoiceStateMachine()
    for step in PATHS[state]:
        m.transition(step)
    assert m.state.value == state
    return m


def test_initial_state_is_idle():
    assert VoiceStateMachine().state is VoiceState.IDLE


def test_state_values_match_the_wire_strings():
    # service.py already sends these exact state strings to the client.
    assert [s.value for s in VoiceState] == ["idle", "listening", "thinking", "speaking"]


@pytest.mark.parametrize("src", STATES)
@pytest.mark.parametrize("dst", STATES)
def test_transition_matrix(src, dst):
    m = _machine_in(src)
    if (src, dst) in LEGAL:
        assert m.transition(dst) is VoiceState(dst)
        assert m.state.value == dst
    else:
        with pytest.raises(VoiceError) as ei:
            m.transition(dst)
        assert ei.value.code == "ILLEGAL_TRANSITION"
        assert ei.value.details == {"from": src, "to": dst}
        assert m.state.value == src  # a rejected transition never moves the machine


def test_jarvis_full_cycle():
    m = VoiceStateMachine()
    for step in ("listening", "thinking", "speaking", "listening", "idle"):
        m.transition(step)
    assert m.state is VoiceState.IDLE


def test_transition_accepts_enum_and_string():
    m = VoiceStateMachine()
    m.transition(VoiceState.LISTENING)
    m.transition("thinking")
    assert m.state is VoiceState.THINKING


def test_unknown_target_state_is_invalid_state():
    m = VoiceStateMachine()
    with pytest.raises(VoiceError) as ei:
        m.transition("sleeping")
    assert ei.value.code == "INVALID_STATE"
    assert m.state is VoiceState.IDLE


def test_voice_error_is_structured():
    m = VoiceStateMachine()
    with pytest.raises(VoiceError) as ei:
        m.transition("speaking")  # idle→speaking is illegal
    err = ei.value
    assert err.code == "ILLEGAL_TRANSITION"
    assert err.message
    assert err.to_dict() == {
        "code": err.code,
        "message": err.message,
        "details": {"from": "idle", "to": "speaking"},
    }
    assert isinstance(err, Exception)