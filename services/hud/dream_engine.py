"""Biomimetic REM Dream Consolidation Engine for Atlas (`services/hud/dream_engine.py`).

Two-gear zero-daemon memory metabolism:
1. Gear 1 — Zero-Token Local Micro-Dream (<5ms, pure Python + SQLite):
   - Character-bigram Dice near-duplicate consolidation (`superseded_by` lineage, salience boost);
   - Noise pruning of transient test/ack fragments;
   - Automatic episodic distillation safety net so `dialogue` entries are NEVER deleted unsummarized.
2. Gear 2 — Deep REM Dream (1 compact JSON LLM call when idle >= 25m or manually triggered):
   - Compresses unconsolidated daily dialogues into permanent dated `episode` milestones (`YYYY-MM-DD`);
   - Extracts durable owner facts, preferences, and project context;
   - Resolves contradictions by linking outdated memories via `superseded_by` instead of keeping conflicting facts;
   - Instant wake-interrupt via `cancel_event` the moment the user speaks or types.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from services.hud.slim_core import SlimCore
    from services.hud.slim_memory import SlimStore


_NOISE_DIALOGUE_RE = re.compile(
    r"^历史对话：(?:测试|喂喂|在不在|听得到吗|123|test|hello|hi)[！!。.~？?\s]*->",
    re.IGNORECASE,
)


def _bigrams(text: str) -> set[str]:
    clean = re.sub(r"[\s\W_]+", "", (text or "").lower())
    clean = re.sub(r"^(?:主人提到|历史对话)", "", clean)
    if len(clean) < 2:
        return {clean} if clean else set()
    return {clean[i : i + 2] for i in range(len(clean) - 1)}


def _dice_sim(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return (2.0 * len(a & b)) / (len(a) + len(b))


def run_micro_dream(store: "SlimStore", *, force_digest_all: bool = False) -> dict[str, int]:
    """Zero-token local synaptic pruning, near-duplicate merging, and episodic safety-net."""
    deduped = 0
    pruned = 0
    episodes = 0

    active_rows = store.list_active_memories(exclude_dialogue=True, limit=400)
    # 1. Near-duplicate consolidation (newest wins, preserves access_count & boosts salience)
    bg_cache = [(r, _bigrams(str(r["text"]))) for r in active_rows]
    superseded_now: set[str] = set()
    for i in range(len(bg_cache)):
        r_new, bg_new = bg_cache[i]
        mid_new = str(r_new["id"])
        if mid_new in superseded_now or len(bg_new) < 4:
            continue
        for j in range(i + 1, len(bg_cache)):
            r_old, bg_old = bg_cache[j]
            mid_old = str(r_old["id"])
            if mid_old in superseded_now or r_new["kind"] != r_old["kind"]:
                continue
            if _dice_sim(bg_new, bg_old) >= 0.84:
                store.mark_superseded(mid_old, mid_new, boost_winner=True)
                superseded_now.add(mid_old)
                deduped += 1

    # 2. Prune trivial noise dialogues
    uncons = store.list_unconsolidated_dialogues(limit=200)
    keep_uncons: list[dict[str, Any]] = []
    for d in uncons:
        if _NOISE_DIALOGUE_RE.search(str(d.get("text") or "")):
            store.delete_memory(str(d["id"]))
            pruned += 1
        else:
            keep_uncons.append(d)

    # 3. Offline episodic digest safety-net when unconsolidated backlog grows large or forced without LLM
    if force_digest_all or len(keep_uncons) >= 120:
        batch = keep_uncons if force_digest_all else keep_uncons[:-40]
        by_date: dict[str, list[dict[str, Any]]] = {}
        for d in batch:
            dt = str(d.get("event_date") or "") or time.strftime("%Y-%m-%d", time.localtime(float(d.get("created_at") or time.time())))
            by_date.setdefault(dt, []).append(d)
        for dt, items in sorted(by_date.items()):
            snippets: list[str] = []
            for it in items[:12]:
                raw = re.sub(r"^历史对话：", "", str(it.get("text") or "")).strip()
                q_part = raw.split("->", 1)[0].strip()[:48]
                if q_part and q_part not in snippets:
                    snippets.append(q_part)
            if snippets:
                ep_text = f"[{dt} 纪要] 当日交互要点：" + "；".join(snippets[:8])
                store.save_memory(ep_text, kind="episode", salience=0.76, event_date=dt)
                episodes += 1
            store.mark_dialogues_consolidated([str(it["id"]) for it in items])

    store.prune_consolidated_dialogues(keep_recent=260)
    return {"deduped": deduped, "pruned": pruned, "episodes": episodes}


def _extract_json_obj(raw: str) -> dict[str, Any] | None:
    s = (raw or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    start = s.find("{")
    end = s.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        obj = json.loads(s[start : end + 1])
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


async def run_dream_cycle(
    core: "SlimCore",
    *,
    cancel_event: asyncio.Event | None = None,
    manual: bool = False,
) -> dict[str, Any]:
    """Execute Micro-Dream + optional single-request Deep REM Dream consolidation."""
    store = core.store
    t0 = time.time()
    micro = await asyncio.to_thread(run_micro_dream, store, force_digest_all=False)

    if cancel_event is not None and cancel_event.is_set():
        return {"ok": False, "interrupted": True, **micro}

    uncons = await asyncio.to_thread(store.list_unconsolidated_dialogues, limit=32)
    min_needed = 1 if manual else 4
    cfg = core.provider_config()
    has_llm = bool(cfg.api_key or "127.0.0.1" in cfg.base_url or "localhost" in cfg.base_url)

    deep_episodes = 0
    new_facts = 0
    conflicts_resolved = 0
    used_llm = False
    summary_note = ""

    if len(uncons) >= min_needed and has_llm:
        existing_facts = await asyncio.to_thread(store.list_active_memories, exclude_dialogue=True, limit=30)
        facts_block = "\n".join(
            f"- id={m['id']} [{m['kind']}] {str(m['text'])[:160]}" for m in existing_facts
        ) or "(暂无已有核心事实)"
        dlg_block = "\n".join(
            f"- ({m.get('event_date') or '近期'}) {str(m['text'])[:220]}" for m in uncons
        )

        sys_msg = (
            "你是 Atlas 本地智能体的『睡眠做梦记忆巩固引擎（REM Dreamer）』。"
            "请阅读【已有长期记忆】与【待整理的近期对话碎片】，完成记忆升华、去重与新旧矛盾消解，严格只输出一个 JSON 对象，格式如下：\n"
            "{\n"
            '  "episodes": [{"date": "YYYY-MM-DD", "summary": "精炼的一句话事件里程碑纪要"}],\n'
            '  "new_facts": [{"kind": "fact|preference|project|family", "text": "值得长期记住的事实或偏好", "salience": 0.85}],\n'
            '  "supersede": [{"old_id": "被推翻或过时的旧记忆id", "new_kind": "fact|preference", "new_text": "更新后的最新状态"}],\n'
            '  "dream_note": "25字以内的本次做梦整理简报"\n'
            "}\n"
            "规则：1. 无新事实时 new_facts 返回 []；2. 仅当新对话明确改变或推翻某条已有长期记忆时才填入 supersede；3. 严禁编造未提及的信息。"
        )
        user_msg = f"【已有长期记忆】\n{facts_block}\n\n【待整理的近期对话碎片】\n{dlg_block}"

        url = cfg.base_url.rstrip("/") + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        if cfg.api_key:
            headers["Authorization"] = f"Bearer {cfg.api_key}"
        payload = {
            "model": cfg.model,
            "messages": [
                {"role": "system", "content": sys_msg},
                {"role": "user", "content": user_msg},
            ],
            "temperature": 0.2,
            "max_tokens": 900,
        }

        try:
            async with httpx.AsyncClient(timeout=35.0, trust_env=False) as client:
                req_task = asyncio.create_task(client.post(url, headers=headers, json=payload))
                if cancel_event is not None:
                    wait_cancel = asyncio.create_task(cancel_event.wait())
                    done, _ = await asyncio.wait({req_task, wait_cancel}, return_when=asyncio.FIRST_COMPLETED)
                    if wait_cancel in done:
                        req_task.cancel()
                        return {"ok": False, "interrupted": True, **micro}
                    wait_cancel.cancel()
                resp = await req_task
                if resp.status_code == 200:
                    data = resp.json()
                    content = (
                        ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                    )
                    parsed = _extract_json_obj(content)
                    if parsed is not None:
                        used_llm = True
                        for ep in (parsed.get("episodes") or [])[:5]:
                            if not isinstance(ep, dict):
                                continue
                            dt = str(ep.get("date") or "").strip()[:10] or time.strftime("%Y-%m-%d")
                            sm = str(ep.get("summary") or "").strip()
                            if sm:
                                store.save_memory(f"[{dt}] {sm}", kind="episode", salience=0.82, event_date=dt)
                                deep_episodes += 1
                        for nf in (parsed.get("new_facts") or [])[:8]:
                            if not isinstance(nf, dict):
                                continue
                            kd = str(nf.get("kind") or "fact").strip()
                            tx = str(nf.get("text") or "").strip()
                            sal = float(nf.get("salience") or 0.85)
                            if tx:
                                store.save_memory(tx, kind=kd, salience=max(0.5, min(1.0, sal)))
                                new_facts += 1
                        for sp in (parsed.get("supersede") or [])[:8]:
                            if not isinstance(sp, dict):
                                continue
                            old_id = str(sp.get("old_id") or "").strip()
                            new_tx = str(sp.get("new_text") or "").strip()
                            new_kd = str(sp.get("new_kind") or "fact").strip()
                            if old_id and new_tx:
                                saved = store.save_memory(new_tx, kind=new_kd, salience=0.90)
                                if saved.get("ok") and saved.get("id") and saved["id"] != old_id:
                                    store.mark_superseded(old_id, str(saved["id"]), boost_winner=True)
                                    conflicts_resolved += 1
                        summary_note = str(parsed.get("dream_note") or "").strip()[:80]
                        store.mark_dialogues_consolidated([str(u["id"]) for u in uncons])
                        store.prune_consolidated_dialogues(keep_recent=260)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    if not used_llm and manual and uncons:
        fb = await asyncio.to_thread(run_micro_dream, store, force_digest_all=True)
        deep_episodes += fb["episodes"]
        summary_note = "已完成本地零 Token 纪要归档与突触去重"

    if not summary_note:
        total_ep = micro["episodes"] + deep_episodes
        summary_note = (
            f"提炼 {total_ep} 条时间纪要、新增 {new_facts} 条长期认知、消解 {conflicts_resolved + micro['deduped']} 处重复/冲突"
            if (total_ep or new_facts or conflicts_resolved or micro["deduped"])
            else "记忆库已处于整洁最优状态"
        )

    stats = store.record_dream_run(
        episodes_added=micro["episodes"] + deep_episodes,
        facts_added=new_facts,
        conflicts_resolved=conflicts_resolved + micro["deduped"],
        pruned=micro["pruned"],
        used_llm=used_llm,
        note=summary_note,
        elapsed_ms=round((time.time() - t0) * 1000),
    )
    if hasattr(store, "hub") and hasattr(store.hub, "sync_markdown_vault"):
        try:
            await asyncio.to_thread(store.hub.sync_markdown_vault)
        except Exception:
            pass
    return {"ok": True, "stats": stats}
