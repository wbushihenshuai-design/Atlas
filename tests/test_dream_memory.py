from __future__ import annotations

from pathlib import Path
from services.hud.dream_engine import run_micro_dream
from services.hud.slim_memory import SlimStore


def test_pyramid_memory_ltp_supersede_and_dream_consolidation(tmp_path: Path) -> None:
    store = SlimStore(db_path=tmp_path / "dream_test.db", legacy_memory_db=None, enable_background_embed=False)

    # 1. Contradiction resolution via `superseded_by`
    old_m = store.save_memory("主人目前使用服务器 A（10.0.0.1）", kind="server")
    new_m = store.save_memory("主人已迁移至服务器 B（10.0.0.2）", kind="server")
    store.mark_superseded(old_m["id"], new_m["id"])

    hits = store.search_memory("服务器", limit=10, hybrid=False)
    hit_ids = [h["id"] for h in hits]
    assert new_m["id"] in hit_ids
    assert old_m["id"] not in hit_ids

    # 2. LTP synaptic reinforcement increments access_count on auto_recall
    recalled = store.auto_recall("帮我看看服务器地址", limit=5)
    assert any(r["id"] == new_m["id"] for r in recalled)
    active = {r["id"]: r for r in store.list_active_memories(exclude_dialogue=True)}
    assert active[new_m["id"]]["access_count"] >= 1

    # 3. Near-duplicate merging in Micro-Dream
    store.save_memory("主人喜欢每天早上喝冰美式咖啡提神", kind="preference")
    store.save_memory("主人喜欢每天早上喝冰美式咖啡来提神", kind="preference")
    res_dup = run_micro_dream(store, force_digest_all=False)
    assert res_dup["deduped"] >= 1

    # 4. Never unsummarized-delete dialogues + episodic distillation + turns_archive
    for i in range(45):
        store.append_turn("ses_demo", f"第{i}轮关于 Rust 桌面端打包的讨论细节", f"已完成第{i}项配置")
    d_status = store.dream_status()
    assert d_status["archive_turns_total"] >= 10  # overflowing >80 rows archived safely!

    res_ep = run_micro_dream(store, force_digest_all=True)
    assert res_ep["episodes"] >= 1
    assert store.dream_status()["episodes_total"] >= 1
    assert store.unconsolidated_dialogue_count() == 0
    store.close()
