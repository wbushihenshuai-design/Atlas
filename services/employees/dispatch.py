"""Dispatch semantics from spec §5.4 R1/R2/R20 + B2/B3/B4/B5/B9/B16.

One resolver shared by single dispatch, batch dispatch and foreground waits;
role/kind timeout matrix; the dispatch meta-rule; batch/turn quotas; team snapshot.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Callable

from services.employees.models import FIXED_ROLES, EmployeeError

# spec §5.4 B2 (0x24f0331a): timeout matrix, seconds.
FIXED_TIMEOUTS = {"scout": 180, "worker": 300, "analyst": 240, "monitor": 600, "reviewer": 240}
KIND_TIMEOUTS = {"view": 180, "work": 300, "review": 240}
TEMP_ROLE_TIMEOUT = 180
TEMP_BARE_TIMEOUT = 300
FLOW_TOTAL_CAP_SECONDS = 45 * 60
# spec §5.4 B4 (0x24f0165c): foreground wait switches to background after ~9 minutes.
FOREGROUND_SWITCH_SECONDS = 9 * 60
# spec §5.4 R20: wait defaults (1~600; bad values fall back to DEFAULT_WAIT).
DEFAULT_WAIT = 30
WAIT_MIN = 1
WAIT_MAX = 600
# spec §5.4 R20 (0x24df81e7): loop test seconds config bounds.
LOOP_TEST_CONFIG_MIN = 1
LOOP_TEST_CONFIG_MAX = 600
LOOP_TEST_CONFIG_DEFAULT = 300
# spec §5.4 B2: review step floor by flow kind.
REVIEW_FLOOR_CODE = 300
REVIEW_FLOOR_RESEARCH = 420

# spec §5.4 R1 (0x24e13b23/0x24e13f13): the meta-rule outranks any example list.
DISPATCH_META_RULE = (
    "派子智能体。判断标准：这件事需要我（情感/判断/跟用户对话）在场吗？不需要就派。"
    "「必派场景列表」只是举例，元规则覆盖一切未列举的同类任务。"
    "并行最大化：多个独立子任务一次 subagent_tool 一起派（schema 支持数组传多任务），不要串行。"
)
# spec §5.4 B4 (0x24f018ff): do trivial/known-location work yourself, dispatch the rest.
DISPATCH_SELF_RULE = (
    "一步就能做完的事、我已经知道在哪的东西，我自己做；要搜好几次网页、翻好几个文件才有答案的，"
    "派员工在后台做，我先接着跟主人说话，不让主人干等。"
)

# spec §5.4 B9 (0x24f05203/0x24f0522a/0x24f0678b): conservative configurable defaults.
DEFAULT_BATCH_LIMIT = 10
DEFAULT_TURN_LIMIT = 20


def normalize_timeout(value: Any) -> int:
    """spec §5.4 R20: positive integers (300.0 counts); 0/negative/fraction/string/bool → 0.

    Returning 0 means «not written» — never an error that blocks the dispatch.
    """
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return value if value > 0 else 0
    if isinstance(value, float):
        if value > 0 and value.is_integer():
            return int(value)
        return 0
    return 0


def default_timeout_for(card: dict[str, Any] | None, *, role: str | None = None) -> int:
    """spec §5.4 B2: fixed by role, custom by kind, temporary 180 / bare 300."""
    if card is not None:
        if not card.get("custom", True) and card.get("role") in FIXED_TIMEOUTS:
            return FIXED_TIMEOUTS[card["role"]]
        return KIND_TIMEOUTS.get(card.get("kind", "work"), KIND_TIMEOUTS["work"])
    if role in FIXED_TIMEOUTS:
        return FIXED_TIMEOUTS[role]
    if role:
        return TEMP_ROLE_TIMEOUT
    return TEMP_BARE_TIMEOUT


def resolve_timeout(card: dict[str, Any] | None, written: Any, *, role: str | None = None) -> int:
    explicit = normalize_timeout(written)
    return explicit if explicit > 0 else default_timeout_for(card, role=role)


def flow_total_cap(timeouts: list[Any]) -> int | None:
    """spec §5.4 B2: any of the three times written → whole flow uncapped; none → 45 minutes."""
    if any(normalize_timeout(value) > 0 for value in timeouts):
        return None
    return FLOW_TOTAL_CAP_SECONDS


def batch_item_timeouts(outer: dict[str, Any], item: dict[str, Any]) -> dict[str, int]:
    """spec §5.4 B2: batch-level times are per-item defaults; an item's own value wins."""
    merged: dict[str, int] = {}
    for key in ("timeout_seconds", "test_seconds", "review_seconds"):
        value = normalize_timeout(item.get(key))
        if value <= 0:
            value = normalize_timeout(outer.get(key))
        merged[key] = value
    return merged


def loop_test_timeout(task_value: Any, config_value: Any, supervisor_timeout: Any) -> int:
    """spec §5.4 R20 (0x24df81e7): task value wins; else max(config 1~600 default 300, min(supervisor, 600))."""
    written = normalize_timeout(task_value)
    if written > 0:
        return written
    config = normalize_timeout(config_value)
    if not LOOP_TEST_CONFIG_MIN <= config <= LOOP_TEST_CONFIG_MAX:
        config = LOOP_TEST_CONFIG_DEFAULT
    supervisor = normalize_timeout(supervisor_timeout)
    return max(config, min(supervisor, LOOP_TEST_CONFIG_MAX) if supervisor > 0 else 0)


def review_timeout(supervisor_timeout: Any, reviewer_default: Any, *, research: bool = False) -> int:
    """spec §5.4 R20/B2: max(supervisor timeout, reviewer default, code 300 / research 420)."""
    floor = REVIEW_FLOOR_RESEARCH if research else REVIEW_FLOOR_CODE
    return max(normalize_timeout(supervisor_timeout), normalize_timeout(reviewer_default), floor)


def wait_seconds(value: Any, *, no_wait_cap: bool = False) -> int:
    """spec §5.4 R20: wait 1~600, bad values → DEFAULT_WAIT; flow no_wait_cap lifts the 600 ceiling."""
    written = normalize_timeout(value)
    if written <= 0:
        return DEFAULT_WAIT
    if no_wait_cap:
        return written
    return min(written, WAIT_MAX)


def should_switch_to_background(elapsed_seconds: float, *, user_message_arrived: bool) -> bool:
    """spec §5.4 B4: foreground wait yields when the master writes or ~9 minutes pass."""
    return bool(user_message_arrived) or elapsed_seconds >= FOREGROUND_SWITCH_SECONDS


@dataclass
class DispatchResolution:
    target: dict[str, Any] | None = None
    temporary: dict[str, Any] | None = None
    candidates: list[dict[str, Any]] = field(default_factory=list)
    rejection_reason: str | None = None
    timeout_seconds: int = 0

    @property
    def resolved(self) -> bool:
        return self.target is not None or self.temporary is not None


def _model_configured(card: dict[str, Any], default_model_ref: str) -> bool:
    # spec §5.4 R2: judge by the provider she would actually use (her own ref, else default).
    return bool((card.get("model_ref") or "").strip() or default_model_ref.strip())


def resolve_dispatch_target(
    roster: list[dict[str, Any]],
    *,
    employee: str | None = None,
    role: str | None = None,
    role_prompt: str | None = None,
    default_model_ref: str = "",
    model_configured: Callable[[dict[str, Any]], bool] | None = None,
) -> DispatchResolution:
    """spec §5.4 R2/B3: id first, then current name (case-insensitive), unique match only.

    Shared by single dispatch, batch dispatch and foreground waits. Reviewer targets
    whose effective model is not configured are refused with a reason.
    """
    active = [card for card in roster if card.get("status", "active") == "active" and card.get("removed_at") is None]
    configured = model_configured or (lambda card: _model_configured(card, default_model_ref))
    target: dict[str, Any] | None = None
    candidates: list[dict[str, Any]] = []
    reason: str | None = None

    if employee:
        by_id = [card for card in active if card["employee_id"] == employee]
        matches = by_id or [card for card in active if card["name"].casefold() == employee.casefold()]
        if len(matches) == 1:
            target = matches[0]
        elif len(matches) > 1:
            candidates = matches
            reason = f"「{employee}」对不上唯一一个人，请写编号。"
        else:
            reason = f"找不到员工「{employee}」。"
    elif role in FIXED_ROLES:
        matches = [card for card in active if card.get("role") == role and not card.get("custom", True)]
        if len(matches) == 1:
            target = matches[0]
        elif len(matches) > 1:
            candidates = matches
            reason = f"角色「{role}」对不上唯一一个人。"
        else:
            reason = f"角色「{role}」的固定员工不在名单里。"
    elif role:
        temporary = {"role": role, "kind": "work", "persona": role_prompt or role,
                     "timeout_seconds": TEMP_ROLE_TIMEOUT, "temporary": True}
        return DispatchResolution(temporary=temporary, timeout_seconds=TEMP_ROLE_TIMEOUT)
    else:
        temporary = {"role": None, "kind": "work", "persona": "执行员",
                     "timeout_seconds": TEMP_BARE_TIMEOUT, "temporary": True}
        return DispatchResolution(temporary=temporary, timeout_seconds=TEMP_BARE_TIMEOUT)

    if target is not None and (target.get("role") == "reviewer" or target.get("kind") == "review"):
        if not configured(target):
            effective = (target.get("model_ref") or "").strip() or default_model_ref.strip() or "默认模型"
            reason = f"{target['name']}的模型没配好（{effective}）。没有换成别的模型，这件活没派。"
            return DispatchResolution(target=None, candidates=[target], rejection_reason=reason,
                                      timeout_seconds=resolve_timeout(target, None))

    timeout = resolve_timeout(target, None, role=role)
    return DispatchResolution(target=target, candidates=candidates, rejection_reason=reason, timeout_seconds=timeout)


class DispatchQuota:
    """spec §5.4 B9: per-batch and per-turn caps; exceeding either dispatches NOTHING."""

    def __init__(self, *, batch_limit: int = DEFAULT_BATCH_LIMIT, turn_limit: int = DEFAULT_TURN_LIMIT):
        if batch_limit < 1 or turn_limit < 1:
            raise ValueError("limits must be positive")
        self.batch_limit = batch_limit
        self.turn_limit = turn_limit
        self._lock = threading.Lock()
        self._turn_count = 0

    def begin_turn(self) -> None:
        with self._lock:
            self._turn_count = 0

    @property
    def turn_count(self) -> int:
        with self._lock:
            return self._turn_count

    def check_batch(self, count: int) -> None:
        if count > self.batch_limit:
            raise EmployeeError(
                "BATCH_LIMIT",
                f"错误: 一批最多 {self.batch_limit} 件，一件都没派。分两批派，或者把相近的几件合成一件。",
            )

    def consume(self, count: int) -> None:
        with self._lock:
            if self._turn_count + count > self.turn_limit:
                raise EmployeeError(
                    "TURN_LIMIT",
                    f"错误: 这一轮已经派了 {self._turn_count} 件，再派 {count} 件超过一轮上限 {self.turn_limit} 件，一件都没派。",
                )
            self._turn_count += count


def mask_who(text: str, limit: int = 20) -> str:
    """spec §5.4 B16: who is masked and at most 20 characters."""
    cleaned = (text or "").strip()
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1] + "…"


def team_snapshot(
    cards: list[dict[str, Any]],
    runs: list[dict[str, Any]],
    *,
    recorded_names: dict[str, str] | None = None,
) -> dict[str, Any]:
    """spec §5.4 B16: waiting (for reviewer) does not count as busy; names resolved by id at snapshot time.

    Deleted/temporary helpers keep the name recorded at dispatch (recorded_names).
    """
    recorded = recorded_names or {}
    by_id = {card["employee_id"]: card for card in cards}
    busy_states = {"queued", "running"}
    entries = []
    busy = 0
    for run in runs:
        if run.get("parent_run_id") is None:
            continue
        employee_id = run.get("employee_id")
        if not employee_id:
            continue
        card = by_id.get(employee_id)
        name = card["name"] if card else recorded.get(employee_id, employee_id)
        state = run.get("state", "")
        if state in busy_states:
            busy += 1
        entries.append({"employee_id": employee_id, "name": name, "state": state,
                        "run_id": run.get("run_id")})
    names = "、".join(dict.fromkeys(entry["name"] for entry in entries))
    return {"team_line": f"团队：{names}" if names else "团队：（空）", "busy": busy, "cards": entries}