"""Cross-language probe for internal/schedulerlogic (Go port of scheduler math).

Run from the repo root:  python internal/schedulerlogic/testdata/probe_schedulerlogic.py

Executes the REAL owner functions in services/scheduler/models.py with no source
modification: _cron_fields, _parse_field, _day_matches (via next_cron_after),
next_cron_after, initial_next, due_plan, parse_time, timestamp, iso_time and
ScheduleSpec.__post_init__ validation. Explicit IANA timezones use zoneinfo (the
tzdata package on Windows); the Go port embeds time/tzdata for the same reason.

Each case prints one JSON line {"case", "out"}; the literal outputs are hardcoded
as alignment pins in internal/schedulerlogic/schedulerlogic_test.go. Infinity
appears as JSON Infinity (Python json default) and maps to math.Inf pins.
"""
from __future__ import annotations

import json
import math
import platform
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from services.scheduler.models import (  # noqa: E402
    ScheduleSpec, SchedulerError, _cron_fields, _parse_field, due_plan,
    initial_next, iso_time, next_cron_after, parse_time, timestamp,
)


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False))


def sets(expr):
    m, h, dom, mon, dow = _cron_fields(expr)
    return {"minute": sorted(m), "hour": sorted(h), "dom": sorted(dom),
            "month": sorted(mon), "dow": sorted(dow)}


def spec(kind="cron", tz="UTC", cron=None, once_at=None, interval=None, start_at=None,
         name="n", handler="h", timeout=30.0):
    return ScheduleSpec(name=name, handler=handler, kind=kind, timezone_name=tz,
                        cron=cron, once_at=once_at, interval_seconds=interval,
                        start_at=start_at, timeout_seconds=timeout)


def epoch(y, mo, d, h=0, mi=0, s=0, tz=timezone.utc):
    return datetime(y, mo, d, h, mi, s, tzinfo=tz).timestamp()


def cron_after(expr, tz, after_ts):
    sp = spec(kind="cron", tz=tz, cron=expr)
    try:
        return {"ok": True, "value": next_cron_after(sp, after_ts)}
    except SchedulerError as exc:
        return {"ok": False, "code": exc.code, "message": str(exc)}


def main():
    emit("python", {"version": platform.python_version(), "platform": sys.platform})

    # ---- _cron_fields valid ----
    for expr in ["* * * * *", "*/15 * * * *", "0 9-17 * * 1-5", "30 2 * * *",
                 "0 0 1 1 *", "5,10,15 0 * * *", "0 0 29 2 *", "*/10 9-17/2 * * 0,6",
                 "0 0 * * 7", "0 0 * * 0-7", "1-31/2 * * * *", "0 0 31 2 *",
                 "  *   *  * * *  ", "0 12 * * 1-5", "59 23 31 12 *"]:
        emit(f"fields[{expr}]", sets(expr))

    # ---- _cron_fields / _parse_field errors (exact ValueError text) ----
    bad = ["* * * *", "* * * * * *", "", "60 * * * *", "* 24 * * *", "* * 0 * *",
           "* * 32 * *", "* * * 0 *", "* * * 13 *", "* * * * 8", "*/0 * * * *",
           "*/-1 * * * *", "*/abc * * * *", "5/ * * * *", "5/2/3 * * * *",
           "10-5 * * * *", "abc * * * *", "1.5 * * * *", "0x10 * * * *",
           "-5 * * * *", "5- * * * *", "1,,2 * * * *", "* * * * 7-0",
           "5-10/0 * * * *", "1-10/2 * * * *"]
    for expr in bad:
        try:
            sets(expr)
            emit(f"fields_err[{expr}]", {"raised": False})
        except ValueError as exc:
            emit(f"fields_err[{expr}]", {"raised": True, "err": str(exc)})

    # ---- int() exotic forms (what _parse_field's int() accepts) ----
    for txt in ["5", " 5 ", "+5", "-5", "1_0", "1_0_0", "5_", "_5", "1__0", "",
                "1.5", "0x10", "abc", "٥", "０１２", "999999999999999999999999"]:
        try:
            emit(f"int[{txt}]", {"ok": True, "value": int(txt)})
        except ValueError as exc:
            emit(f"int[{txt}]", {"ok": False, "err": str(exc)})

    # ---- next_cron_after basic (UTC) ----
    base = epoch(2026, 1, 1)  # 2026-01-01T00:00:00Z Thursday
    emit("base_epoch", base)
    for expr, after in [("0 0 * * *", base), ("*/15 * * * *", base),
                        ("30 2 * * *", base), ("0 9-17 * * 1-5", base),
                        ("0 0 1 1 *", base), ("59 23 31 12 *", base),
                        ("0 0 * * *", base + 0.5), ("0 0 * * *", base - 1.0),
                        ("0 0 * * *", -0.5), ("* * * * *", base)]:
        emit(f"cron_after[{expr}|{after}]", cron_after(expr, "UTC", after))

    # ---- day-of-week / day-of-month OR-AND semantics ----
    # 2026-01-01 is Thursday (cron dow=4). Probe a week of midnights.
    for expr in ["0 0 * * 4", "0 0 1 * *", "0 0 1 * 4", "0 0 2 * 4", "0 0 * * 0",
                 "0 0 13 * 5"]:
        emit(f"dow_dom[{expr}]", cron_after(expr, "UTC", base))

    # ---- explicit timezones (non-DST) ----
    emit("kolkata", cron_after("30 2 * * *", "Asia/Kolkata", base))
    emit("kathmandu", cron_after("30 2 * * *", "Asia/Kathmandu", base))
    emit("fixed_offset", cron_after("0 0 * * *", "Etc/GMT+5", base))

    # ---- DST: America/New_York ----
    # 2026 spring forward: Mar 8 02:00 -> 03:00 local. 02:30 does not exist.
    spring_before = epoch(2026, 3, 8, 5, 0)  # 05:00Z = 00:00 EST Mar 8
    emit("dst_spring_skip", cron_after("30 2 * * *", "America/New_York", spring_before))
    emit("dst_spring_0300", cron_after("0 3 * * *", "America/New_York", spring_before))
    # 2026 fall back: Nov 1 02:00 EDT -> 01:00 EST. 01:30 occurs twice.
    fall_before = epoch(2026, 11, 1, 4, 0)  # 04:00Z = 00:00 EDT Nov 1
    first = cron_after("30 1 * * *", "America/New_York", fall_before)
    emit("dst_fall_first", first)
    if first["ok"]:
        emit("dst_fall_second", cron_after("30 1 * * *", "America/New_York", first["value"]))
    # due_plan spanning the repeated hour: next_run_at = first 01:30, now = after second.
    if first["ok"]:
        sp = spec(kind="cron", tz="America/New_York", cron="30 1 * * *")
        second = next_cron_after(sp, first["value"])
        cnt, latest, future = due_plan(sp, first["value"], second + 60)
        emit("dst_fall_due_plan", {"count": cnt, "latest": latest, "future": future})

    # ---- DST: Australia/Lord_Howe (+10:30 / +11, 30-min shift) ----
    # 2026 DST starts Oct 4 02:00 -> 02:30 local.
    lh_before = epoch(2026, 10, 3, 13, 0)  # 13:00Z Oct 3 = 23:30 +10:30 Oct 3
    emit("lord_howe_spring", cron_after("15 2 * * *", "Australia/Lord_Howe", lh_before))

    # ---- CRON_NO_OCCURRENCE (Feb 30 never exists) ----
    emit("no_occurrence", cron_after("0 0 30 2 *", "UTC", base))

    # ---- initial_next ----
    emit("initial_once", initial_next(spec(kind="once", once_at="2026-01-02T03:04:05Z"), base))
    emit("initial_interval", initial_next(spec(kind="interval", interval=3600), base))
    emit("initial_interval_start", initial_next(spec(kind="interval", interval=60,
                                                     start_at="2026-01-01T00:00:00Z"), base + 100))
    emit("initial_cron", initial_next(spec(kind="cron", cron="0 0 * * *"), base))
    emit("initial_cron_start", initial_next(spec(kind="cron", cron="0 0 * * *",
                                                 start_at="2026-01-01T12:00:00Z"), base))

    # ---- due_plan ----
    sp_once = spec(kind="once", once_at="2026-01-01T00:00:00Z")
    emit("due_future", due_plan(sp_once, base + 100, base))
    emit("due_once", due_plan(sp_once, base, base))
    sp_int = spec(kind="interval", interval=3600)
    cnt, latest, future = due_plan(sp_int, base, base + 7200 + 1800)
    emit("due_interval", {"count": cnt, "latest": latest, "future": future})
    cnt, latest, future = due_plan(sp_int, base, base)  # exactly at next
    emit("due_interval_exact", {"count": cnt, "latest": latest, "future": future})
    sp_cron = spec(kind="cron", cron="0 * * * *")  # hourly
    cnt, latest, future = due_plan(sp_cron, base, base + 5 * 3600)
    emit("due_cron_hourly", {"count": cnt, "latest": latest, "future": future})
    # MISSED_RANGE_TOO_LARGE: every-minute cron, >10000 due
    sp_min = spec(kind="cron", cron="* * * * *")
    try:
        due_plan(sp_min, base, base + 10001 * 60)
        emit("due_missed_range", {"raised": False})
    except SchedulerError as exc:
        emit("due_missed_range", {"raised": True, "code": exc.code, "message": str(exc)})
    # exactly 10000 due is allowed
    cnt, latest, future = due_plan(sp_min, base, base + 9999 * 60)
    emit("due_10000_ok", {"count": cnt, "latest": latest, "future": future})

    # ---- parse_time / timestamp ----
    for v in ["2026-01-02T03:04:05Z", "2026-01-02T03:04:05+00:00",
              "2026-01-02T03:04:05.123456+00:00", "2026-01-02T03:04:05+08:00",
              "2026-01-02T03:04:05.123456789Z", "2026-01-02 03:04:05+00:00"]:
        try:
            emit(f"parse_time[{v}]", {"ok": True, "ts": timestamp(v), "iso": parse_time(v).isoformat()})
        except ValueError as exc:
            emit(f"parse_time[{v}]", {"ok": False, "err": str(exc)})
    for v in ["2026-01-02T03:04:05", "2026-01-02", "not-a-date"]:
        try:
            timestamp(v)
            emit(f"parse_time_err[{v}]", {"raised": False})
        except ValueError as exc:
            emit(f"parse_time_err[{v}]", {"raised": True, "err": str(exc)})

    # ---- iso_time ----
    for v in [0.0, 0.000001, 0.1234565, 0.123456, 1767225600.0, 1767225600.123,
              1767225600.999999, 1767323045.123, 253402300799.0]:
        try:
            emit(f"iso_time[{v}]", {"ok": True, "value": iso_time(v)})
        except (ValueError, OSError, OverflowError) as exc:
            emit(f"iso_time[{v}]", {"ok": False, "errtype": type(exc).__name__, "err": str(exc)})
    for v in [-1.0, -0.000001]:
        try:
            emit(f"iso_time_neg[{v}]", {"ok": True, "value": iso_time(v)})
        except (ValueError, OSError, OverflowError) as exc:
            emit(f"iso_time_neg[{v}]", {"ok": False, "errtype": type(exc).__name__, "err": str(exc)})

    # ---- ScheduleSpec validation ----
    def validate(**kw):
        try:
            spec(**kw)
            return {"raised": False}
        except ValueError as exc:
            return {"raised": True, "err": str(exc)}
        except Exception as exc:
            return {"raised": True, "errtype": type(exc).__name__, "err": str(exc)}

    emit("spec_no_name", validate(name=""))
    emit("spec_no_handler", validate(handler=""))
    emit("spec_bad_kind", validate(kind="weekly"))
    emit("spec_bad_tz", validate(tz="Mars/Olympus"))
    emit("spec_empty_tz", validate(tz=""))
    emit("spec_once_missing", validate(kind="once"))
    emit("spec_interval_zero", validate(kind="interval", interval=0))
    emit("spec_interval_none", validate(kind="interval"))
    emit("spec_cron_missing", validate(kind="cron"))
    emit("spec_cron_bad", validate(kind="cron", cron="60 * * * *"))
    emit("spec_once_bad_ts", validate(kind="once", once_at="nope"))
    emit("spec_start_bad_ts", validate(kind="interval", interval=60, start_at="nope"))
    # timeout checks must use a valid kind so the timeout guard is reached.
    emit("spec_timeout_zero", validate(kind="interval", interval=60, timeout=0))
    emit("spec_timeout_neg", validate(kind="interval", interval=60, timeout=-1))
    emit("spec_timeout_ok", validate(kind="interval", interval=60, timeout=0.5))
    emit("spec_local_tz", validate(tz="Local"))
    emit("spec_valid_cron", validate(kind="cron", cron="*/5 * * * *", tz="America/New_York"))
    emit("spec_valid_once", validate(kind="once", once_at="2026-01-02T03:04:05Z"))
    emit("spec_valid_interval", validate(kind="interval", interval=60))

    # ---- huge-int cron fields: Python int() is arbitrary precision, then the
    # range check rejects; the Go port saturates so the observable error matches.
    for expr in ["999999999999999999999999 * * * *", "5-999999999999999999999999 * * * *"]:
        try:
            sets(expr)
            emit(f"huge_int[{expr}]", {"raised": False})
        except ValueError as exc:
            emit(f"huge_int[{expr}]", {"raised": True, "err": str(exc)})

    # ---- ZoneInfo key validation (path-like keys are a documented divergence) ----
    for k in ["Local", "UTC", "Etc/UTC", "America/New_York", "../etc/passwd", "/UTC"]:
        try:
            spec(tz=k, kind="interval", interval=60)
            emit(f"tzkey[{k}]", {"raised": False})
        except Exception as exc:
            emit(f"tzkey[{k}]", {"raised": True, "errtype": type(exc).__name__, "err": str(exc)})


if __name__ == "__main__":
    main()