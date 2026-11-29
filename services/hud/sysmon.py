"""Live host telemetry for the Jarvis HUD top bar (zero extra pip dependencies).

Uses `psutil` when available and falls back cleanly to Linux `/proc/*` + stdlib
`shutil.disk_usage` so VM202 `.venv` needs zero new packages.
"""
from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Any

try:
    import psutil  # type: ignore[import-not-found]
except ImportError:
    psutil = None

_NET_LAST = {"t": 0.0, "sent": 0, "recv": 0}
_CPU_LAST = {"idle": 0, "total": 0}


def _linux_cpu_pct() -> int | None:
    stat_path = Path("/proc/stat")
    if not stat_path.is_file():
        return None
    try:
        first = stat_path.read_text(encoding="ascii").splitlines()[0].split()
        vals = [int(x) for x in first[1:]]
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        total = sum(vals)
        d_total = total - _CPU_LAST["total"]
        d_idle = idle - _CPU_LAST["idle"]
        _CPU_LAST["total"] = total
        _CPU_LAST["idle"] = idle
        if d_total <= 0:
            return 0
        return max(0, min(100, round(100.0 * (1.0 - d_idle / d_total))))
    except Exception:
        return None


def _linux_mem_pct() -> int | None:
    mem_path = Path("/proc/meminfo")
    if not mem_path.is_file():
        return None
    try:
        kv: dict[str, int] = {}
        for line in mem_path.read_text(encoding="ascii").splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                parts = v.strip().split()
                if parts and parts[0].isdigit():
                    kv[k.strip()] = int(parts[0])
        total = kv.get("MemTotal", 0)
        avail = kv.get("MemAvailable", kv.get("MemFree", 0))
        if total <= 0:
            return None
        return max(0, min(100, round(100.0 * (total - avail) / total)))
    except Exception:
        return None


def _linux_net_bytes() -> tuple[int, int] | None:
    dev_path = Path("/proc/net/dev")
    if not dev_path.is_file():
        return None
    try:
        recv_sum = 0
        sent_sum = 0
        for line in dev_path.read_text(encoding="ascii").splitlines()[2:]:
            if ":" not in line:
                continue
            iface, rest = line.split(":", 1)
            if iface.strip() == "lo":
                continue
            cols = rest.split()
            if len(cols) >= 9:
                recv_sum += int(cols[0])
                sent_sum += int(cols[8])
        return sent_sum, recv_sum
    except Exception:
        return None


def sample() -> dict[str, Any] | None:
    """Return `{cpu, mem, up, down, disk_free}` for HUD `sysUpdate`."""
    now = time.time()
    if psutil is not None:
        io = psutil.net_io_counters()
        dt = now - _NET_LAST["t"] if _NET_LAST["t"] else 0.0
        up = (io.bytes_sent - _NET_LAST["sent"]) / dt if dt > 0 else 0.0
        down = (io.bytes_recv - _NET_LAST["recv"]) / dt if dt > 0 else 0.0
        _NET_LAST.update(t=now, sent=io.bytes_sent, recv=io.bytes_recv)
        root = "C:\\" if os.name == "nt" else "/"
        out: dict[str, Any] = {
            "cpu": round(psutil.cpu_percent(interval=None)),
            "mem": round(psutil.virtual_memory().percent),
            "up": max(0, round(up)),
            "down": max(0, round(down)),
            "disk_free": round(100 - psutil.disk_usage(root).percent),
        }
        return out

    cpu = _linux_cpu_pct()
    mem = _linux_mem_pct()
    if cpu is None or mem is None:
        return None
    net = _linux_net_bytes()
    up_rate, down_rate = 0, 0
    if net is not None:
        sent, recv = net
        dt = now - _NET_LAST["t"] if _NET_LAST["t"] else 0.0
        if dt > 0 and _NET_LAST["t"] > 0:
            up_rate = max(0, round((sent - _NET_LAST["sent"]) / dt))
            down_rate = max(0, round((recv - _NET_LAST["recv"]) / dt))
        _NET_LAST.update(t=now, sent=sent, recv=recv)
    try:
        du = shutil.disk_usage("/")
        disk_free = round(100.0 * du.free / du.total) if du.total else 0
    except Exception:
        disk_free = 0
    return {"cpu": cpu, "mem": mem, "up": up_rate, "down": down_rate, "disk_free": disk_free}
