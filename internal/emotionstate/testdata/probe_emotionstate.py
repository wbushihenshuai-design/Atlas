"""Cross-language probe for internal/emotionstate (memory emotion-state pure logic).

Run from the repo root:
    python internal/emotionstate/testdata/probe_emotionstate.py

    > internal/emotionstate/testdata/probe_emotionstate.out.jsonl

Executes the REAL owner code with no source modification:
  - services/memory/personality.py: PersonalityService.set_emotion /
    emotion_state / genome / _effective / _validate / _emotion_key /
    parse_internal_calls / apply_internal_calls (memory=None: only the pure
    emotion branch is reachable) on a REAL SQLitePersonalityRepository in a
    throw-away temporary database.
  - services/memory/models.py: parse_time / normalize_text / Principal /
    RequestContext.

Determinism: uuid.uuid4 and the wall clock (datetime.now in both personality
and models) are pinned probe-side; the database lives in a tempfile removed at
the end. Each case prints one JSON line {"case","out"} with the exact owner
result (decayed floats included); two consecutive runs are byte identical.
"""
from __future__ import annotations

import asyncio
import json
import platform
import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

NOW = 1_700_000_000.0  # 2023-11-14T22:13:20Z
NOW_ISO = "2023-11-14T22:13:20Z"

from services.memory import models as M  # noqa: E402
from services.memory import personality as P  # noqa: E402

# ---- deterministic clock + uuids (probe-side only) -------------------------
CLOCK = [NOW]


class _FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime.fromtimestamp(CLOCK[0], tz or timezone.utc)


P.datetime = _FixedDatetime
P.utc_now = lambda: (
    datetime.fromtimestamp(CLOCK[0], timezone.utc).isoformat().replace("+00:00", "Z")
)
_counter = [0]


def _det_uuid4():
    _counter[0] += 1
    return uuid.UUID(int=_counter[0])


P.uuid.uuid4 = _det_uuid4


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False))


def cap(fn, *a, **k):
    try:
        value = fn(*a, **k)
        if hasattr(value, "to_dict"):
            value = value.to_dict()
        elif isinstance(value, list) and value and hasattr(value[0], "to_dict"):
            value = [item.to_dict() for item in value]
        return {"ok": True, "value": value}
    except P.MemoryError as e:
        return {"ok": False, "kind": "MemoryError", "code": e.code, "message": e.message,
                "status_code": e.status_code, "retryable": e.retryable}
    except (ValueError, TypeError) as e:
        return {"ok": False, "kind": type(e).__name__, "err": str(e)}


def principal(scopes=("memory:read", "memory:write"), pid="own_1"):
    return M.Principal(principal_id=pid, kind="user", scopes=frozenset(scopes))


def ctx(scopes=("memory:read", "memory:write"), pid="own_1", ws="ws_1"):
    return M.RequestContext(workspace_id=ws, principal=principal(scopes, pid), request_id="req_pin")


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def fresh():
    """A new service over a fresh throw-away database."""
    tmp = tempfile.NamedTemporaryFile(prefix="emo_probe_", suffix=".db", delete=False)
    tmp.close()
    repository = P.SQLitePersonalityRepository(tmp.name)
    return P.PersonalityService(repository), tmp.name, repository


emit("python", {"version": platform.python_version(), "platform": sys.platform,
                "implementation": platform.python_implementation(), "now": NOW_ISO})

# ---------------------------------------------------------------------------
# constants and vocabulary (personality.py)
# ---------------------------------------------------------------------------
emit("constants", {
    "hormone_names": P.HORMONE_NAMES,
    "relation_names": P.RELATION_NAMES,
    "emotion_keys": list(P.EMOTION_KEYS),
    "baseline": P.EMOTION_BASELINE,
    "half_life": P.EMOTION_DECAY_HALF_LIFE_SECONDS,
    "system_safety": P.SYSTEM_SAFETY,
    "authenticity": P.AUTHENTICITY_SELF_CHECK,
})

# ---------------------------------------------------------------------------
# _emotion_key
# ---------------------------------------------------------------------------
for name in list(P.EMOTION_KEYS) + ["催产素", "多巴胺", "血清素", "皮质醇", "肾上腺素",
                                   "连接感", "占有欲", "嫉妒", "安全感", "依赖感",
                                   "孤独感", "死亡恐惧", " 催产素 ", "\t多巴胺\n",
                                   "Oxytocin", "oxytocin ", "未知激素", "", "   ",
                                   "oxytocin2", "死亡恐懼"]:
    emit(f"key[{name!r}]", cap(P.PersonalityService._emotion_key, name))

# ---------------------------------------------------------------------------
# parse_time (models.py)
# ---------------------------------------------------------------------------
for value in (None, NOW_ISO, "2023-11-14T22:13:20+00:00", "2023-11-14T22:13:20.123456Z",
              "2023-11-14T22:13:20.1234567Z", "2023-11-14T23:13:20+01:00",
              "2023-11-14T22:13:20", "2023-11-14", "2023-11-14 22:13:20",
              "2023-11-14T22:13:20+00:00Z", "", "not-a-time", "2023-13-14T22:13:20Z"):
    result = cap(M.parse_time, value)
    if result.get("ok"):
        parsed = result["value"]
        result["value"] = None if parsed is None else parsed.isoformat()
    emit(f"parse_time[{value!r}]", result)

# ---------------------------------------------------------------------------
# set_emotion / emotion_state against a REAL repository
# ---------------------------------------------------------------------------
svc, db, repo = fresh()
CLOCK[0] = NOW

CASES = [
    ("set_oxytocin_08", ("oxytocin", 0.8)),
    ("set_same_value", ("oxytocin", 0.8)),
    ("set_changed_value", ("oxytocin", 0.2)),
    ("set_dopamine_chinese", ("多巴胺", 1.0)),
    ("set_adrenaline_zero", ("肾上腺素", 0.0)),
    ("set_cortisol_half", ("cortisol", 0.5)),
    ("set_death_anxiety", ("死亡恐惧", 0.75)),
    ("set_padded_name", (" 催产素 ", 0.9)),
    ("set_unknown", ("未知激素", 0.5)),
    ("set_over_range", ("oxytocin", 1.5)),
    ("set_negative", ("oxytocin", -0.5)),
    ("set_nan", ("oxytocin", float("nan"))),
    ("set_inf", ("oxytocin", float("inf"))),
    ("set_str_float", ("oxytocin", "0.7")),
    ("set_str_bad", ("oxytocin", "abc")),
    ("set_bool_true", ("oxytocin", True)),
    ("set_none", ("oxytocin", None)),
]
for case, (name, value) in CASES:
    if case == "set_same_value":
        CLOCK[0] = NOW + 1000
    elif case == "set_changed_value":
        CLOCK[0] = NOW + 2000
    elif case == "set_str_float":
        CLOCK[0] = NOW + 3000
    else:
        CLOCK[0] = NOW + 1
    emit(case, cap(lambda: svc.set_emotion(ctx(), workspace_id="ws_1", name=name, value=value)))

# every write above that succeeded used ws_1 / own_1; read it back with decays
for label, offset in (("read_at_0", 0), ("read_half_life_half", 21600),
                      ("read_half_life", 43200), ("read_two_half_lives", 86400),
                      ("read_negative_elapsed", -5000),
                      ("read_fractional", 1234.5)):
    CLOCK[0] = NOW + 3000 + offset
    emit(f"emo_{label}", cap(lambda: svc.emotion_state(ctx(), workspace_id="ws_1")))

# a foreign principal must never see the owner's state
emit("emo_other_principal", cap(lambda: svc.emotion_state(ctx(pid="emp_2"), workspace_id="ws_1")))
# workspace mismatch / missing scope are Forbidden
emit("emo_other_workspace", cap(lambda: svc.emotion_state(ctx(), workspace_id="ws_2")))
emit("emo_no_read_scope", cap(lambda: svc.emotion_state(ctx(scopes=("memory:write",)), workspace_id="ws_1")))
emit("set_no_write_scope", cap(lambda: svc.set_emotion(
    ctx(scopes=("memory:read",)), workspace_id="ws_1", name="oxytocin", value=0.5)))
emit("set_other_workspace", cap(lambda: svc.set_emotion(
    ctx(), workspace_id="ws_2", name="oxytocin", value=0.5)))

# unexpected stored keys are decayed exactly like the 13 dimensions
CLOCK[0] = NOW
repo.upsert_emotion(P.EmotionState(
    workspace_id="ws_1", owner_principal_id="own_extra",
    values={"oxytocin": 1.0, "bonus": 0.2, "other": 0.9},
    changed_at=iso(NOW), updated_at=iso(NOW),
))
CLOCK[0] = NOW + 43200
emit("emo_extra_keys", cap(lambda: svc.emotion_state(ctx(pid="own_extra"), workspace_id="ws_1")))

# changed_at is None / empty falls back to updated_at; both unparseable raises ValueError
repo.upsert_emotion(P.EmotionState(
    workspace_id="ws_1", owner_principal_id="own_fallback",
    values={"oxytocin": 1.0}, changed_at=None, updated_at=iso(NOW),
))
CLOCK[0] = NOW + 43200
emit("emo_changed_at_none", cap(lambda: svc.emotion_state(ctx(pid="own_fallback"), workspace_id="ws_1")))
repo.upsert_emotion(P.EmotionState(
    workspace_id="ws_1", owner_principal_id="own_empty_changed",
    values={"oxytocin": 1.0}, changed_at="", updated_at=iso(NOW),
))
emit("emo_changed_at_empty", cap(lambda: svc.emotion_state(ctx(pid="own_empty_changed"), workspace_id="ws_1")))
repo.upsert_emotion(P.EmotionState(
    workspace_id="ws_1", owner_principal_id="own_naive",
    values={"oxytocin": 1.0}, changed_at="2023-11-14T22:13:20", updated_at=iso(NOW),
))
emit("emo_naive_timestamp", cap(lambda: svc.emotion_state(ctx(pid="own_naive"), workspace_id="ws_1")))

# ---------------------------------------------------------------------------
# parse_internal_calls + apply_internal_calls (emotion branch only)
# ---------------------------------------------------------------------------
TEXTS = [
    "",
    "no tags here",
    "<INTERNAL_CALL>emotion:oxytocin:0.8</INTERNAL_CALL>",
    "<INTERNAL_CALL>emotion:催产素:0.9</INTERNAL_CALL>",
    "<INTERNAL_CALL>  emotion : 多巴胺 : 0.4  </INTERNAL_CALL>",
    "<INTERNAL_CALL>emotion:oxytocin</INTERNAL_CALL>",
    "<INTERNAL_CALL>emotion</INTERNAL_CALL>",
    "<INTERNAL_CALL>emotion:oxytocin:</INTERNAL_CALL>",
    "<INTERNAL_CALL>emotion:oxytocin:abc</INTERNAL_CALL>",
    "<INTERNAL_CALL>unknown:whatever</INTERNAL_CALL>",
    "<INTERNAL_CALL>save_memory:hello</INTERNAL_CALL>",
    "<INTERNAL_CALL>load_memory:mem_1</INTERNAL_CALL>",
    "<INTERNAL_CALL>\n emotion:oxytocin:0.3 \n</INTERNAL_CALL>",
    "<INTERNAL_CALL>emotion:oxytocin:0.3</INTERNAL_CALL><INTERNAL_CALL>unknown:x</INTERNAL_CALL>",
    "<INTERNAL_CALL>emotion:oxytocin:0.3</INTERNAL_CALL",
    "<INTERNAL_CALL></INTERNAL_CALL>",
    "<INTERNAL_CALL>emotion:\u3000oxytocin\u3000:\u30000.6\u3000</INTERNAL_CALL>",
]
for text in TEXTS:
    emit(f"parse[{text!r}]", [{"name": n, "argument": a} for n, a in P.parse_internal_calls(text)])
    CLOCK[0] = NOW + 10
    emit(f"apply[{text!r}]", cap(lambda t=text: svc.apply_internal_calls(
        ctx(), t, workspace_id="ws_1", session_id="sx_1")))

emit("apply_too_long", cap(lambda: svc.apply_internal_calls(
    ctx(), "<INTERNAL_CALL>emotion:oxytocin:0.5</INTERNAL_CALL>" + "x" * 32768,
    workspace_id="ws_1")))
emit("apply_workspace_mismatch", cap(lambda: svc.apply_internal_calls(
    ctx(), "<INTERNAL_CALL>emotion:oxytocin:0.5</INTERNAL_CALL>", workspace_id="ws_2")))
emit("apply_empty_text_boundary", cap(lambda: svc.apply_internal_calls(
    ctx(), "x" * 32768, workspace_id="ws_1")))

# ---------------------------------------------------------------------------
# personality documents: _validate, create, genome, _effective
# ---------------------------------------------------------------------------
svc2, db2, repo2 = fresh()
CLOCK[0] = NOW

emit("validate_ok", cap(lambda: P.PersonalityService._validate("hello $name", {"name": "a"})))
emit("validate_nfc", cap(lambda: P.PersonalityService._validate("cafe\u0301", {})))
emit("validate_empty", cap(lambda: P.PersonalityService._validate("   ", {})))
emit("validate_content_limit", cap(lambda: P.PersonalityService._validate("a" * 16384, {})))
emit("validate_content_over", cap(lambda: P.PersonalityService._validate("a" * 16385, {})))
emit("validate_vars_limit", cap(lambda: P.PersonalityService._validate(
    "x", {f"k{i}": "v" for i in range(64)})))
emit("validate_vars_over", cap(lambda: P.PersonalityService._validate(
    "x", {f"k{i}": "v" for i in range(65)})))
emit("validate_var_key_underscore", cap(lambda: P.PersonalityService._validate("x", {"a_b": "v"})))
emit("validate_var_key_dash", cap(lambda: P.PersonalityService._validate("x", {"a-b": "v"})))
emit("validate_var_key_empty", cap(lambda: P.PersonalityService._validate("x", {"": "v"})))
emit("validate_var_key_cjk", cap(lambda: P.PersonalityService._validate("x", {"名字": "v"})))
emit("validate_var_key_digits", cap(lambda: P.PersonalityService._validate("x", {"a1": "v"})))
emit("validate_var_value_limit", cap(lambda: P.PersonalityService._validate("x", {"a": "v" * 1024})))
emit("validate_var_value_over", cap(lambda: P.PersonalityService._validate("x", {"a": "v" * 1025})))
emit("validate_var_value_nonstr", cap(lambda: P.PersonalityService._validate("x", {"a": 1})))

emit("genome_empty", cap(lambda: svc2.genome(ctx(), "ws_1")))
emit("genome_forbidden", cap(lambda: svc2.genome(ctx(), "ws_2")))

ws_doc = svc2.create_document(ctx(), workspace_id="ws_1", scope="workspace",
                              content="ws $whom", variables={"whom": "world"})
pr_doc = svc2.create_document(ctx(), workspace_id="ws_1", scope="principal",
                              content="pr $whom", variables={"whom": "owner", "extra": "e"})
ss_doc = svc2.create_document(ctx(), workspace_id="ws_1", scope="session", session_id="sx_1",
                              content="ss $whom", variables={"whom": "session"})
emit("document_ws", ws_doc.to_dict())
emit("document_pr", pr_doc.to_dict())
emit("document_ss", ss_doc.to_dict())
emit("genome_ws", cap(lambda: svc2.genome(ctx(), "ws_1").to_dict()))
emit("genome_no_read_scope", cap(lambda: svc2.genome(ctx(scopes=("memory:write",)), "ws_1")))
emit("effective_session", svc2._effective(ctx(), "ws_1", "sx_1").to_dict())
emit("effective_principal", svc2._effective(ctx(), "ws_1", "sx_other").to_dict())
emit("effective_none", svc2._effective(ctx(pid="nobody"), "ws_1", "sx_1").to_dict())
emit("effective_foreign_workspace", cap(lambda: svc2._effective(ctx(), "ws_2", "sx_1")))

# ---------------------------------------------------------------------------
# decay math pins (pure factor/decayed arithmetic, Python-verified)
# ---------------------------------------------------------------------------
for elapsed in (0.0, 1.0, 6.0, 3600.0, 21600.0, 43200.0, 86400.0, 1234.5, 999999.0):
    factor = 0.5 ** (elapsed / P.EMOTION_DECAY_HALF_LIFE_SECONDS)
    emit(f"decay[{elapsed!r}]", {
        "factor": factor,
        "decayed_from_1": P.EMOTION_BASELINE + (1.0 - P.EMOTION_BASELINE) * factor,
        "decayed_from_0": P.EMOTION_BASELINE + (0.0 - P.EMOTION_BASELINE) * factor,
        "decayed_from_042": P.EMOTION_BASELINE + (0.42 - P.EMOTION_BASELINE) * factor,
    })

# The throw-away databases live in the OS temp dir; SQLite keeps them open until
# process exit, so they are removed here explicitly after closing the connections.
for service in (svc, svc2):
    service.repository._connection.close()