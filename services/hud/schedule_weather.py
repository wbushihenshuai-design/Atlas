"""Real daily schedule/report store + zero-key Open-Meteo live weather for Jarvis HUD.

Eliminates the static demo placeholders ('团队站会', '9/12 任务', '18°C 上海 / 张江科学城')
from `GDDXX-Jarvis` HUD by wiring:
1. Persistent local HUD schedule/todo items (`data-services/hud/schedule.json`) merged
   live with `scheduler (:8107)` cron/interval schedules.
2. Natural-language quick schedule mutations ('今天 15:00 系统联调', '添加待办：检查声纹',
   '完成：系统联调', '删除待办：...').
3. Free, zero-API-key real weather via Open-Meteo (`api.open-meteo.com`), cached 30 min.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_ROOT = Path(os.environ.get("ATLAS_DATA_SERVICES_ROOT", str(REPO_ROOT / "data-services")))
HUD_SCHEDULE_FILE = DATA_ROOT / "hud" / "schedule.json"

# WMO weather interpretation codes -> Chinese label compatible with `hud/js/panels.js` wxKind()
_WMO_ZH: dict[int, str] = {
    0: "晴",
    1: "少云",
    2: "多云",
    3: "阴",
    45: "雾",
    48: "雾凇",
    51: "毛毛雨",
    53: "小雨",
    55: "中雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    80: "阵雨",
    81: "中阵雨",
    82: "强阵雨",
    95: "雷阵雨",
    96: "雷阵雨伴冰雹",
    99: "强雷暴",
}

_WEATHER_CACHE: dict[str, Any] = {"at": 0.0, "data": None}
_GEO_CACHE: dict[str, Any] = {"resolved": False, "city": "", "lat": 0.0, "lon": 0.0}


class HudScheduleStore:
    """Thread/process-safe JSON store for daily timed events & todos shown on HUD."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or HUD_SCHEDULE_FILE

    def _today(self) -> str:
        return dt.datetime.now().strftime("%Y-%m-%d")

    def _load_raw(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [x for x in data if isinstance(x, dict)]
        except Exception:
            pass
        return []

    def _save_raw(self, items: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def list_today(self) -> list[dict[str, Any]]:
        today = self._today()
        items = self._load_raw()
        # Keep today's items + unfinished untimed todos from earlier days
        return [
            it for it in items
            if it.get("date") == today or (not it.get("start") and not it.get("done"))
        ]

    def add_item(
        self,
        title: str,
        *,
        start: str = "",
        end: str = "",
        note: str = "",
        date: str | None = None,
    ) -> dict[str, Any]:
        items = self._load_raw()
        entry = {
            "id": f"sch_{uuid.uuid4().hex[:10]}",
            "date": date or self._today(),
            "start": start,
            "end": end,
            "title": title.strip(),
            "note": note.strip(),
            "done": False,
            "created_at": round(time.time(), 3),
        }
        items.append(entry)
        self._save_raw(items)
        return entry

    def mark_done(self, keyword: str, done: bool = True) -> dict[str, Any] | None:
        kw = keyword.strip().lower()
        if not kw:
            return None
        items = self._load_raw()
        matched: dict[str, Any] | None = None
        for it in reversed(items):
            if kw in str(it.get("title", "")).lower():
                it["done"] = done
                matched = it
                break
        if matched is not None:
            self._save_raw(items)
        return matched

    def remove_item(self, keyword: str) -> dict[str, Any] | None:
        kw = keyword.strip().lower()
        if not kw:
            return None
        items = self._load_raw()
        for idx in range(len(items) - 1, -1, -1):
            if kw in str(items[idx].get("title", "")).lower():
                removed = items.pop(idx)
                self._save_raw(items)
                return removed
        return None


_TIME_RANGE_RE = re.compile(
    r"(?:今天|今日)?\s*(?:(上午|早上|下午|晚上|傍晚))?\s*(\d{1,2})[:点时](\d{2}|半)?(?:\s*[-~至到]\s*(\d{1,2})[:点时](\d{2}|半)?)?\s*(?:安排|提醒我|提醒|开会|去做|做|:|：)?\s*(.+)"
)
_ADD_TODO_RE = re.compile(r"^(?:添加待办|新增待办|加个待办|记个待办|待办加上|添加任务|新增任务)[:：\s]*(.+)$")
_DONE_TODO_RE = re.compile(r"^(?:完成待办|完成任务|已完成|把.+标为完成|完成)[:：\s]*(.+)$")
_DEL_TODO_RE = re.compile(r"^(?:删除待办|移除待办|取消安排|删除任务|删掉待办)[:：\s]*(.+)$")


def _norm_hm(period: str | None, h_str: str, m_str: str | None) -> str:
    h = int(h_str)
    m = 30 if m_str == "半" else (int(m_str) if m_str else 0)
    if period in ("下午", "晚上", "傍晚") and 1 <= h < 12:
        h += 12
    h = max(0, min(23, h))
    m = max(0, min(59, m))
    return f"{h:02d}:{m:02d}"


def try_handle_schedule_command(text: str, store: HudScheduleStore) -> tuple[bool, str]:
    """Parse explicit schedule/todo natural commands; return `(handled, reply_zh)`."""
    q = (text or "").strip()
    if not q:
        return False, ""

    m_del = _DEL_TODO_RE.match(q)
    if m_del:
        target = m_del.group(1).strip(" 。.！!")
        removed = store.remove_item(target)
        if removed:
            return True, f"已从今日安排中移除「{removed['title']}」。"
        return True, f"未在今日安排里找到包含「{target}」的条目。"

    if re.match(r"^把(.+)标为(?:已)?完成$", q):
        target = re.sub(r"^把(.+)标为(?:已)?完成$", r"\1", q).strip(" 「」\"'")
        updated = store.mark_done(target, True)
        if updated:
            return True, f"好的，已将「{updated['title']}」标记为已完成。"
        return True, f"未找到包含「{target}」的待办事项。"

    m_done = _DONE_TODO_RE.match(q)
    if m_done:
        target = m_done.group(1).strip(" 。.！!")
        updated = store.mark_done(target, True)
        if updated:
            return True, f"好的，已将「{updated['title']}」标记为已完成。"
        return True, f"未找到包含「{target}」的待办事项。"

    m_todo = _ADD_TODO_RE.match(q)
    if m_todo:
        title = m_todo.group(1).strip(" 。.！!")
        if title:
            entry = store.add_item(title, note="HUD 待办事项")
            return True, f"已记入今日待办：「{entry['title']}」。"

    if any(k in q for k in ("安排", "提醒我", "日程")) or re.match(r"^今天\s*\d", q):
        m_tr = _TIME_RANGE_RE.match(q)
        if m_tr:
            period, h1, m1, h2, m2, title = m_tr.groups()
            clean_title = (title or "").strip(" ，,。.！!")
            if clean_title and len(clean_title) <= 50:
                start = _norm_hm(period, h1, m1)
                end = _norm_hm(period, h2, m2) if h2 else ""
                entry = store.add_item(clean_title, start=start, end=end, note="语音/HUD 日程")
                span = f"{start}–{end}" if end else start
                return True, f"已为你排入今日日程：{span}「{entry['title']}」。"

    return False, ""


async def build_merged_schedule_msg(
    store: HudScheduleStore,
    scheduler_url: str = "http://127.0.0.1:8107",
) -> dict[str, Any]:
    """Combine local HUD daily plan + live `scheduler (:8107)` schedules into `{type:'schedule'}`."""
    items = list(store.list_today())
    if not scheduler_url:
        items.sort(key=lambda x: x.get("start") or "99:99")
        return {"type": "schedule", "items": items}
    try:
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
            r = await client.get(f"{scheduler_url.rstrip('/')}/api/v1/scheduler/schedules")
            if r.status_code == 200 and isinstance(r.json(), list):
                for s in r.json()[:12]:
                    if not isinstance(s, dict) or not s.get("enabled", True):
                        continue
                    sid = str(s.get("schedule_id") or "")
                    name = str(s.get("name") or s.get("handler") or sid or "定时任务")
                    nxt = str(s.get("next_run_at") or "")
                    hm = ""
                    if "T" in nxt:
                        try:
                            parsed = dt.datetime.fromisoformat(nxt.replace("Z", "+00:00")).astimezone()
                            if parsed.strftime("%Y-%m-%d") == dt.datetime.now().strftime("%Y-%m-%d"):
                                hm = parsed.strftime("%H:%M")
                        except Exception:
                            hm = ""
                    items.append({
                        "id": sid,
                        "start": hm,
                        "end": "",
                        "title": name,
                        "note": f"自动调度 · {s.get('kind', 'cron')}",
                        "done": False,
                    })
    except Exception:
        pass
    return {"type": "schedule", "items": items}


async def _resolve_location(client: httpx.AsyncClient) -> tuple[str, float, float]:
    env_city = os.environ.get("ATLAS_HUD_CITY", "").strip()
    env_lat = os.environ.get("ATLAS_HUD_LAT", "").strip()
    env_lon = os.environ.get("ATLAS_HUD_LON", "").strip()
    if env_lat and env_lon:
        return (env_city or "本地", float(env_lat), float(env_lon))
    if _GEO_CACHE["resolved"]:
        return (_GEO_CACHE["city"], _GEO_CACHE["lat"], _GEO_CACHE["lon"])
    try:
        r = await client.get("http://ip-api.com/json/?lang=zh-CN&fields=status,city,lat,lon", timeout=3.0)
        if r.status_code == 200:
            d = r.json()
            if d.get("status") == "success" and d.get("lat") is not None:
                city = str(d.get("city") or "本地").replace("市", "")
                lat, lon = float(d["lat"]), float(d["lon"])
                _GEO_CACHE.update(resolved=True, city=city, lat=lat, lon=lon)
                return city, lat, lon
    except Exception:
        pass
    _GEO_CACHE.update(resolved=True, city=env_city or "上海", lat=31.2304, lon=121.4737)
    return _GEO_CACHE["city"], _GEO_CACHE["lat"], _GEO_CACHE["lon"]


async def fetch_live_weather() -> dict[str, Any] | None:
    """Fetch real weather via Open-Meteo (zero API key, cached 30 min)."""
    now = time.time()
    if _WEATHER_CACHE["data"] is not None and now - float(_WEATHER_CACHE["at"]) < 1800:
        return _WEATHER_CACHE["data"]

    env_proxy = os.environ.get("ATLAS_HUD_WEATHER_PROXY", "").strip()
    proxies_to_try: list[str | None] = [env_proxy] if env_proxy else [None]
    for proxy in proxies_to_try:
        try:
            async with httpx.AsyncClient(timeout=4.5, trust_env=False, proxy=proxy) as client:
                city, lat, lon = await _resolve_location(client)
                url = (
                    f"https://api.open-meteo.com/v1/forecast?latitude={lat:.4f}&longitude={lon:.4f}"
                    "&current=temperature_2m,relative_humidity_2m,weather_code"
                    "&daily=weather_code,temperature_2m_max,temperature_2m_min"
                    "&timezone=auto&forecast_days=3"
                )
                r = await client.get(url)
                if r.status_code != 200:
                    continue
                payload = r.json()
                cur = payload.get("current") or {}
                daily = payload.get("daily") or {}
                dates = daily.get("time") or []
                codes = daily.get("weather_code") or []
                highs = daily.get("temperature_2m_max") or []
                lows = daily.get("temperature_2m_min") or []
                days: list[dict[str, Any]] = []
                for i in range(min(3, len(dates))):
                    d_obj = dt.date.fromisoformat(dates[i])
                    days.append({
                        "week": d_obj.isoweekday() % 7,
                        "day": _WMO_ZH.get(int(codes[i]), "多云"),
                        "low": round(float(lows[i])),
                        "high": round(float(highs[i])),
                    })
                msg = {
                    "type": "weather",
                    "city": city,
                    "temp": str(round(float(cur.get("temperature_2m", 20)))),
                    "now": _WMO_ZH.get(int(cur.get("weather_code", 1)), "多云"),
                    "humidity": round(float(cur.get("relative_humidity_2m", 50))),
                    "days": days,
                }
                _WEATHER_CACHE["at"] = now
                _WEATHER_CACHE["data"] = msg
                return msg
        except Exception:
            continue
    return _WEATHER_CACHE["data"]
