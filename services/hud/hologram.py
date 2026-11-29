"""3D particle machine hologram archive & projection (adapted from GDDXX-Jarvis, GPL-3.0).

Serves the 7 built-in MIT engineering teardowns in `holo_samples/` plus any user
additions placed in `~/.jarvis/holo/`. Pure stdlib — decoupled from external globals.
"""
from __future__ import annotations

import base64
import json
import math
import random
import re
import struct
import time
from pathlib import Path
from typing import Any, Callable

SAMPLES = Path(__file__).resolve().parent / "holo_samples"
USER_HOLO = Path.home() / ".jarvis" / "holo"
PLACES = [USER_HOLO, SAMPLES]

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


def _figures() -> list[tuple[Path, str]]:
    seen: list[tuple[Path, str]] = []
    for d in PLACES:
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
        }
        stem = f.stem[:-6] if f.stem.endswith("-light") else f.stem
        for c in [f.with_suffix(".holo.json"), *[d / (stem + ".holo.json") for d in PLACES]]:
            if c.is_file():
                try:
                    mt = c.stat().st_mtime
                    cached = _THUMB_CACHE.get(str(c))
                    if not cached or cached[0] != mt:
                        _THUMB_CACHE[str(c)] = (mt, _thumb(json.loads(c.read_text(encoding="utf-8"))))
                    item["thumb"] = _THUMB_CACHE[str(c)][1]
                    break
                except Exception:
                    continue
        out.append(item)
    return out


def _pick_figure(query: str) -> tuple[Path, str] | None:
    want = (query or "").lower()
    best: tuple[Path, str] | None = None
    best_score = -1.0
    for f, text in _figures():
        m = re.search(r'role="img" aria-label="([^"]+)"', text)
        hay = (f.stem + " " + (m.group(1)[:300] if m else "")).lower()
        words = [w for w in re.findall(r"[a-z0-9]+", want) if len(w) > 2]
        score = float(sum(2 for w in words if w in hay))
        for key, z in ZH.items():
            if key in hay:
                score += sum(2.0 + len(alias) for alias in z.get("aliases", []) if alias in want)
        if score > best_score:
            best_score = score
            best = (f, text)
    if best_score >= 2.0:
        return best
    # Default fallback to raptor-engine when user says "拆解一台发动机" generically
    for f, text in _figures():
        if "raptor" in f.stem:
            return (f, text)
    return figs[0] if (figs := _figures()) else None


def build_show_message(f: Path, text: str) -> dict[str, Any]:
    data, svg, label = _parse(text)
    key = next((k for k in ZH if k in (f.stem + " " + label).lower()), None)
    z = ZH.get(key or "", {})
    labels = {p: {"name": v[0], "say": v[1]} for p, v in z.get("labels", {}).items()}
    cloud = None
    stem = f.stem[:-6] if f.stem.endswith("-light") else f.stem
    for c in [f.with_suffix(".holo.json"), *[d / (stem + ".holo.json") for d in PLACES]]:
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


def show_by_stem(stem: str, emit: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    for f, text in _figures():
        if f.stem == stem:
            msg = build_show_message(f, text)
            emit(msg)
            return {"ok": True, "title": msg["title"]}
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
        picked = _pick_figure(q)
        if picked:
            msg = build_show_message(*picked)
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
