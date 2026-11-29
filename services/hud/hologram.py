"""3D particle machine hologram archive & projection (adapted from GDDXX-Jarvis, GPL-3.0).

Serves the bundled lightweight demo teardown in `holo_samples/`, the cloud-unlock
high-precision models listed in `holo_catalog.json` (cached under `data/holo_cache/`
after WeChat activation), plus any user additions placed in `~/.jarvis/holo/`.
Pure stdlib — decoupled from external globals.
"""
from __future__ import annotations

import base64
import json
import math
import os
import random
import re
import struct
import time
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[2]
SAMPLES = Path(__file__).resolve().parent / "holo_samples"
CATALOG_FILE = Path(__file__).resolve().parent / "holo_catalog.json"
USER_HOLO = Path.home() / ".jarvis" / "holo"


def cache_dir() -> Path:
    """Local cache for cloud-unlocked high-precision point clouds (Plan C)."""
    return Path(os.environ.get("ATLAS_HOLO_CACHE_DIR", str(REPO_ROOT / "data" / "holo_cache")))


def places() -> list[Path]:
    return [USER_HOLO, SAMPLES, cache_dir()]

ZH: dict[str, dict[str, Any]] = {
    "raptor": {
        "title": "RAPTOR 2 · 全流量分级燃烧发动机",
        "aliases": ["raptor", "猛禽", "spacex", "rocket engine", "火箭发动机"],
        "labels": {
            "nozzle": ["喷管", "出口 1.3 米 · 甲烷再生冷却"],
            "downcomer": ["下降管与主燃料阀", "液态甲烷送进冷却夹套"],
            "controller": ["发动机控制器与线束", "7 根主控制线束"],
            "plumbing": ["传感与吹扫管路", "7 根传感管 + 9 根供给点火管"],
            "lox": ["液氧导管与主阀", "从涡轮泵送往预燃室"],
            "ftp": ["甲烷涡轮泵与富燃预燃室", "由富燃燃气驱动"],
            "hotgas": ["热燃气歧管", "富燃燃气送往主喷注器"],
            "chamber": ["喷注器与主燃烧室", "300 bar · 230 吨推力"],
            "orpb": ["富氧预燃室", "全部液氧经此进入"],
            "otp": ["液氧涡轮泵", "由富氧燃气驱动"],
            "gimbal": ["万向节与推力座", "双向偏转矢量控制"],
        },
    },
    "car-engine": {
        "title": "INLINE-4 · 四缸内燃机总成",
        "aliases": ["car engine", "汽车发动机", "内燃机", "四缸"],
        "labels": {},
    },
    "aircraft-turbofan": {
        "title": "TURBOFAN · 航空大涵道比涡扇发动机",
        "aliases": ["turbofan", "涡扇", "航空发动机", "飞机发动机"],
        "labels": {},
    },
    "gas-turbine": {
        "title": "GAS TURBINE · 重型燃气轮机",
        "aliases": ["gas turbine", "燃气轮机", "燃机"],
        "labels": {},
    },
    "gearbox": {
        "title": "GEARBOX · 多级齿轮变速箱",
        "aliases": ["gearbox", "变速箱", "齿轮箱"],
        "labels": {},
    },
    "electric-motor": {
        "title": "ELECTRIC MOTOR · 三相感应电机",
        "aliases": ["electric motor", "电机", "电动机", "马达"],
        "labels": {},
    },
    "centrifugal-pump": {
        "title": "CENTRIFUGAL PUMP · 工业离心泵",
        "aliases": ["pump", "离心泵", "水泵"],
        "labels": {},
    },
}

_CURRENT: dict[str, Any] = {}
_LAST_SHOW: dict[str, Any] = {}
_THUMB_CACHE: dict[str, tuple[float, str]] = {}
_CATALOG_CACHE: tuple[float, list[dict[str, Any]]] | None = None


def cloud_catalog() -> list[dict[str, Any]]:
    """Manifest of all 7 teardowns: 1 bundled demo + 6 cloud-unlock models."""
    global _CATALOG_CACHE
    try:
        mt = CATALOG_FILE.stat().st_mtime
        if _CATALOG_CACHE and _CATALOG_CACHE[0] == mt:
            return _CATALOG_CACHE[1]
        data = json.loads(CATALOG_FILE.read_text(encoding="utf-8"))
        models = [m for m in data.get("models", []) if isinstance(m, dict) and m.get("model_id")]
        _CATALOG_CACHE = (mt, models)
        return models
    except Exception:
        return []


def _cached_holo(stem: str) -> Path | None:
    p = cache_dir() / f"{stem}.holo.json"
    return p if p.is_file() else None


def _thumb_cached(path: Path) -> str:
    try:
        mt = path.stat().st_mtime
        cached = _THUMB_CACHE.get(str(path))
        if not cached or cached[0] != mt:
            _THUMB_CACHE[str(path)] = (mt, _thumb(json.loads(path.read_text(encoding="utf-8"))))
        return _THUMB_CACHE[str(path)][1]
    except Exception:
        return ""


def _figures() -> list[tuple[Path, str]]:
    seen: list[tuple[Path, str]] = []
    for d in places():
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.html")):
            try:
                if f.stat().st_size > 30_000_000:
                    continue
                head = f.read_text(encoding="utf-8", errors="ignore")
                if 'class="it"' in head and "const D = " in head:
                    seen.append((f, head))
            except Exception:
                continue
    return seen


def _parse(text: str) -> tuple[dict[str, Any], str, str]:
    at = text.index("const D = ")
    data = json.loads(text[at + 10 : text.index(";\n", at)])
    svgs = re.findall(r"<svg\b[^>]*>.*?</svg>", text, flags=re.S)
    svg = next((s for s in svgs if 'class="it"' in s and "data-k=" in s), None)
    if not svg:
        raise ValueError("no parts in figure")
    label = re.search(r'role="img" aria-label="([^"]+)"', text) or re.search(r'aria-label="([^"]{40,})"', text)
    return data, svg, (label.group(1) if label else "")


def _thumb(cloud: dict[str, Any], n: int = 900) -> str:
    raw = base64.b64decode(cloud["points"])
    pts = list(struct.iter_unpack("<hhhBB", raw))
    wire = [p for p in pts if p[3] != 1] or pts
    rnd = random.Random(3)
    pick = rnd.sample(wire, min(n, len(wire)))
    v = (0.8, -0.6, 0.45)
    lv = math.sqrt(sum(c * c for c in v))
    v = (v[0] / lv, v[1] / lv, v[2] / lv)
    r = (-v[1], v[0], 0.0)
    lr = math.hypot(r[0], r[1]) or 1.0
    r = (r[0] / lr, r[1] / lr, 0.0)
    u = (v[1] * r[2] - v[2] * r[1], v[2] * r[0] - v[0] * r[2], v[0] * r[1] - v[1] * r[0])
    xy = [((p[0] * r[0] + p[1] * r[1]), -(p[0] * u[0] + p[1] * u[1] + p[2] * u[2])) for p in pick]
    if not xy:
        return ""
    xs, ys = [a for a, _ in xy], [b for _, b in xy]
    x0, y0 = min(xs), min(ys)
    scale = 100.0 / max(max(xs) - x0, max(ys) - y0, 1.0)
    ox = (100.0 - (max(xs) - x0) * scale) / 2.0
    oy = (100.0 - (max(ys) - y0) * scale) / 2.0
    return "".join(f"M{(a - x0) * scale + ox:.1f} {(b - y0) * scale + oy:.1f}h0" for a, b in xy)


def catalog() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    figs = _figures()
    stems = {f.stem for f, _ in figs}
    for f, text in figs:
        if f.stem.endswith("-light") and f.stem[:-6] in stems:
            continue
        try:
            data, _, label = _parse(text)
        except Exception:
            continue
        key = next((k for k in ZH if k in (f.stem + " " + label).lower()), None)
        z = ZH.get(key or "", {})
        title = (z.get("title") or re.split(r"[:,]| hanging", label)[0] or f.stem)[:42]
        if title in seen_titles:
            continue
        seen_titles.add(title)
        pieces = {k: v for k, v in data.get("pieces", {}).items() if k != "stand"}
        names = [(z.get("labels", {}).get(k) or (v.get("name", k),))[0] for k, v in pieces.items()]
        item: dict[str, Any] = {
            "file": f.stem,
            "title": title,
            "parts": len(pieces),
            "names": names[:14],
            "desc": (label.split(". ", 1)[1] if ". " in label else "")[:160],
            "src": "内置" if f.parent == SAMPLES else "本地",
            "at": int(f.stat().st_mtime),
            "thumb": "",
            "bundled": f.parent == SAMPLES,
            "locked": False,
        }
        stem = f.stem[:-6] if f.stem.endswith("-light") else f.stem
        for c in [f.with_suffix(".holo.json"), *[d / (stem + ".holo.json") for d in places()]]:
            if c.is_file():
                item["thumb"] = _thumb_cached(c)
                break
        out.append(item)
    # Cloud-unlock high-precision models from the manifest (cached locally once unlocked).
    seen_files = {it["file"] for it in out}
    for m in cloud_catalog():
        stem = str(m["model_id"])
        if stem in seen_files:
            continue
        cached = _cached_holo(stem)
        labels = m.get("labels") or {}
        out.append({
            "file": stem,
            "title": str(m.get("title") or stem)[:42],
            "parts": int(m.get("parts") or len(labels)),
            "names": [str(v.get("name", k)) for k, v in labels.items()][:14],
            "desc": str(m.get("desc") or "")[:160],
            "src": "云端",
            "at": int(cached.stat().st_mtime) if cached else 0,
            "thumb": _thumb_cached(cached) if cached else "",
            "bundled": False,
            "locked": cached is None,
        })
    return out


def _score_hay(want: str, hay: str, aliases: list[str]) -> float:
    words = [w for w in re.findall(r"[a-z0-9]+", want) if len(w) > 2]
    score = float(sum(2 for w in words if w in hay))
    score += sum(2.0 + len(alias) for alias in aliases if alias in want)
    return score


def _best_figure(query: str) -> tuple[Path, str, float] | None:
    want = (query or "").lower()
    best: tuple[Path, str] | None = None
    best_score = -1.0
    for f, text in _figures():
        m = re.search(r'role="img" aria-label="([^"]+)"', text)
        hay = (f.stem + " " + (m.group(1)[:300] if m else "")).lower()
        key = next((k for k in ZH if k in hay), None)
        aliases = ZH.get(key or "", {}).get("aliases", [])
        score = _score_hay(want, hay, aliases)
        if score > best_score:
            best_score = score
            best = (f, text)
    if best and best_score >= 2.0:
        return (best[0], best[1], best_score)
    return None


def _best_cloud(query: str) -> tuple[dict[str, Any], float] | None:
    want = (query or "").lower()
    best: dict[str, Any] | None = None
    best_score = -1.0
    for m in cloud_catalog():
        hay = f"{m.get('model_id', '')} {m.get('title', '')} {m.get('name_zh', '')}".lower()
        aliases = [str(a).lower() for a in m.get("aliases", [])]
        score = _score_hay(want, hay, aliases)
        if score > best_score:
            best_score = score
            best = m
    if best and best_score >= 2.0:
        return (best, best_score)
    return None


def build_show_message(f: Path, text: str) -> dict[str, Any]:
    data, svg, label = _parse(text)
    key = next((k for k in ZH if k in (f.stem + " " + label).lower()), None)
    z = ZH.get(key or "", {})
    labels = {p: {"name": v[0], "say": v[1]} for p, v in z.get("labels", {}).items()}
    cloud = None
    stem = f.stem[:-6] if f.stem.endswith("-light") else f.stem
    for c in [f.with_suffix(".holo.json"), *[d / (stem + ".holo.json") for d in places()]]:
        if c.is_file():
            try:
                cloud = json.loads(c.read_text(encoding="utf-8"))
                break
            except Exception:
                continue
    msg: dict[str, Any] = {
        "type": "machine",
        "action": "show",
        "data": data,
        "labels": labels,
        "title": z.get("title") or re.split(r"[:,]| hanging", label)[0][:42],
        "at": time.time(),
    }
    if cloud is not None:
        msg["cloud"] = cloud
    else:
        msg["svg"] = svg
    _LAST_SHOW.clear()
    _LAST_SHOW.update(msg)
    _CURRENT.clear()
    _CURRENT.update({"pieces": data.get("pieces", {}), "labels": labels, "at": time.time(), "title": msg["title"]})
    return msg


def _cloud_show_message(m: dict[str, Any], cloud_path: Path) -> dict[str, Any]:
    """Render a cloud-unlocked model from its cached point cloud alone (no figure page)."""
    cloud = json.loads(cloud_path.read_text(encoding="utf-8"))
    labels = {p: {"name": str(v.get("name", p)), "say": str(v.get("say", ""))}
              for p, v in (m.get("labels") or {}).items()}
    stagger = m.get("stagger") or [p for p in cloud.get("pieces", []) if p != "stand"]
    data = {"pieces": labels, "stagger": stagger, "V": m.get("view") or [0.8, -0.6, 0.45]}
    msg: dict[str, Any] = {
        "type": "machine",
        "action": "show",
        "data": data,
        "labels": labels,
        "title": str(m.get("title") or m["model_id"])[:42],
        "at": time.time(),
        "cloud": cloud,
    }
    _LAST_SHOW.clear()
    _LAST_SHOW.update(msg)
    _CURRENT.clear()
    _CURRENT.update({"pieces": data["pieces"], "labels": labels, "at": time.time(), "title": msg["title"]})
    return msg


def show_by_stem(stem: str, emit: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    for f, text in _figures():
        if f.stem == stem:
            msg = build_show_message(f, text)
            emit(msg)
            return {"ok": True, "title": msg["title"]}
    m = next((x for x in cloud_catalog() if x.get("model_id") == stem), None)
    if m is not None:
        cached = _cached_holo(stem)
        if cached is not None:
            msg = _cloud_show_message(m, cached)
            emit(msg)
            return {"ok": True, "title": msg["title"]}
        return {"ok": False, "locked": True, "model_id": stem,
                "title": str(m.get("title") or stem), "error": "cloud model not unlocked"}
    return {"ok": False, "error": f"unknown hologram: {stem}"}


def match_spoken_command(text: str, emit: Callable[[dict[str, Any]], None]) -> str | None:
    """Detect direct visual scene commands so HUD 3D spectacles respond immediately."""
    q = (text or "").strip()
    low = q.lower()
    if re.search(r"收起全息|关闭全息|退出拆解|关闭拆解", q):
        emit({"type": "machine", "action": "hide"})
        emit({"type": "starship", "action": "hide"})
        emit({"type": "roadster", "action": "hide"})
        emit({"type": "optimus", "action": "hide"})
        emit({"type": "earth", "action": "hide"})
        _CURRENT.clear()
        return "好的，已收起全息投影。"
    if _CURRENT and time.time() - _CURRENT.get("at", 0) < 600:
        if re.search(r"组装|装回|复原|合拢", q):
            emit({"type": "machine", "action": "assemble", "ensure": dict(_LAST_SHOW)})
            return f"正在将 {_CURRENT.get('title', '全息模型')} 按逆序重新组装。"
        if re.search(r"再拆|拆开看看|重新拆", q):
            emit({"type": "machine", "action": "disassemble", "ensure": dict(_LAST_SHOW)})
            return f"正在重新拆解 {_CURRENT.get('title', '全息模型')}。"
        if re.search(r"点火|喷火|演示工作原理", q):
            emit({"type": "machine", "action": "demo", "ensure": dict(_LAST_SHOW)})
            return "点火序列启动，请注意观察推进剂流向、预燃室与主燃烧室羽流。"
    if re.search(r"拆解|拆开|全息投影|看看.*内部结构", q):
        fig = _best_figure(q)
        cld = _best_cloud(q)
        if cld and (not fig or cld[1] > fig[2]):
            m = cld[0]
            cached = _cached_holo(str(m["model_id"]))
            if cached is not None:
                msg = _cloud_show_message(m, cached)
                emit(msg)
                return f"已为你全息投影并拆解 {msg['title']}，你可以拖动旋转或点击单个总成查看。"
            emit({"type": "holo_locked", "file": str(m["model_id"]), "title": str(m.get("title") or "")})
            return (f"「{m.get('name_zh') or m['model_id']}」是云端高精度模型：请先微信扫码关注「狮宝网络」公众号完成免费激活，"
                    "再在 3D 拆解库中解锁下载，即可立刻全息投影。")
        if fig is None:
            fs = _figures()
            if fs:
                fig = (fs[0][0], fs[0][1], 0.0)
        if fig:
            msg = build_show_message(fig[0], fig[1])
            emit(msg)
            return f"已为你全息投影并拆解 {msg['title']}，你可以拖动旋转或点击单个总成查看。"
    if re.search(r"星舰|starship", low):
        emit({"type": "starship", "action": "show"})
        return "已展开星舰发射与助推器回收全息推演。"
    if re.search(r"roadster|跑车悬停", low):
        emit({"type": "roadster", "action": "show"})
        return "已投影 Roadster 全息悬停模型。"
    if re.search(r"optimus|擎天柱|人形机器人", low):
        emit({"type": "optimus", "action": "show"})
        return "已投影 Optimus 步态运动全息演示。"
    if re.search(r"地球此刻|看看地球|全球态势", q):
        emit({"type": "earth", "action": "show"})
        return "正在展开地球实时态势全息球。"
    return None
