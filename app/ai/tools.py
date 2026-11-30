"""
The read-only tools a model may call, over this machine's log tables: the
home MCP server's nine, and `match_context` (TBA data, `home/REQUESTS.md` R5).

**The contract is the home MCP server's** (`pit/mcp_server.py` in the home
repo, `home/HANDOFF.md` M5): same tool names, same arguments, same result
keys, so prompts and checks written against one work against the other. Every
result echoes the arguments it ran with as `args`; an unknown session is
`{"args": …, "error": …}`, never an exception. Lists are capped at `MAX_ROWS`
with `truncated: true`. Floats are rounded to 4 places, which is the figure a
model copies and the checker compares against.

Figures are chosen as `app/robot/diagnostics.py` chooses them (the pit board
and these tools must never disagree) but returned as numbers, not formatted
strings, with `detail` as a dict of the supporting figures.

There is no free-form SQL tool, on purpose: for a local model, the tools are
the safety rail. Only SELECTs on `series`, `signal`, `device`, `fault_event`,
`log_session` and `samples.sample_1s`.
"""

from __future__ import annotations

import json
import math
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from app.db import db
from app.robot.diagnostics import BROWNOUT_V, FAULT_PRIORITY, LOOP_PERIOD_MS

MAX_ROWS = 200      # an LLM's context is the budget
FAULT_RANKS = 4     # the first four of FAULT_PRIORITY are red on the pit board

_APP_SUFFIXES = {
    " Stator Motor Current": "stator_a",
    " Supply Motor Current": "supply_a",
    " PDH Current": "pdh_a",
    " Temp F": "temp_f",
}


# ── which connection ─────────────────────────────────────────────────────

# The app's own connection by default. A run off the GUI thread brings its
# own (`local.ThreadDB`) for that thread, so a long analysis never shares a
# connection, or a transaction, with the panels.
_current: ContextVar = ContextVar("ai_db", default=None)


def connection():
    return _current.get() or db


@contextmanager
def using(handle):
    """Run the tools (and the local sink) on `handle` within this block."""
    token = _current.set(handle)
    try:
        yield handle
    finally:
        _current.reset(token)


# ── helpers ──────────────────────────────────────────────────────────────

def _clean(v: Any) -> Any:
    if isinstance(v, float):
        return None if not math.isfinite(v) else round(v, 4)
    return v


def _rows(sql: str, params: tuple = ()) -> list[dict]:
    return [{k: _clean(r[k]) for k in r.keys()} for r in connection().fetchall(sql, params)]


def _session_id(uid: str) -> int | None:
    row = connection().fetchone("SELECT id FROM log_session WHERE uid = ?", (uid,))
    return row["id"] if row else None


def _missing(args: dict) -> dict:
    return {"args": args, "error": f"no session {args.get('session_uid')!r}; use list_sessions"}


def _cap(rows: list) -> tuple[list, bool]:
    return rows[:MAX_ROWS], len(rows) > MAX_ROWS


def _num(sid: int, name: str, col: str = "v_max") -> float | None:
    agg = "MIN" if col == "v_min" else "MAX"
    col = {"v_min": "v_min", "v_max": "v_max", "v_mean": "v_mean", "v_last": "v_last"}[col]
    row = connection().fetchone(f"""SELECT {agg}(se.{col}) x FROM series se
                          JOIN signal s ON s.id = se.signal_id
                          WHERE se.session_id = ? AND s.name = ?""", (sid, name))
    return _clean(row["x"]) if row and row["x"] is not None else None


def _mean(sid: int, name: str) -> float | None:
    row = connection().fetchone("""SELECT AVG(se.v_mean) x FROM series se
                         JOIN signal s ON s.id = se.signal_id
                         WHERE se.session_id = ? AND s.name = ?""", (sid, name))
    return _clean(row["x"]) if row and row["x"] is not None else None


# ── the tools ────────────────────────────────────────────────────────────

def list_sessions(match_key: str | None = None, since: str | None = None,
                  limit: int = 20) -> dict[str, Any]:
    args = {"match_key": match_key, "since": since, "limit": limit}
    limit = max(1, min(int(limit), 100))
    rows = _rows(
        """SELECT ls.uid, ls.source_name AS name, ls.match_key, ls.started_at, ls.duration_s,
                  NULL AS origin,
                  (SELECT COUNT(*) FROM series se WHERE se.session_id = ls.id) AS n_series,
                  (SELECT COALESCE(SUM(se.n_stored), 0) FROM series se
                    WHERE se.session_id = ls.id) AS n_samples,
                  0 AS deleted
           FROM log_session ls
           WHERE ls.uid IS NOT NULL AND (? IS NULL OR ls.match_key = ?)
             AND (? IS NULL OR ls.imported_at >= ?)
           ORDER BY ls.imported_at DESC, ls.id DESC LIMIT ?""",
        (match_key, match_key, since, since, limit))
    return {"args": args, "sessions": rows}


def session_overview(session_uid: str) -> dict[str, Any]:
    args = {"session_uid": session_uid}
    s = _session_id(session_uid)
    if s is None:
        return _missing(args)
    vit: list[dict] = []

    # `signal` / `column`: the series the figure was read from, so a chart of
    # it can be drawn (pipeline chart options); None for a derived figure.
    def add(label, value, unit, status, detail=None, signal=None, column=None):
        vit.append({"label": label, "value": value, "unit": unit, "status": status,
                    "detail": detail, "signal": signal, "column": column})

    batt = "SupplyVoltage"
    sag = _num(s, batt, "v_min")
    if sag is None:
        batt = "SystemStats/BatteryVoltage"
        sag = _num(s, batt, "v_min")
    rest = _num(s, "SupplyVoltage") or _num(s, "SystemStats/BatteryVoltage")
    if sag is not None:
        status = "fault" if sag <= BROWNOUT_V else "warn" if sag <= BROWNOUT_V + 1.0 else "ok"
        add("Battery sag", sag, "V", status, {"rest_v": rest, "brownout_v": BROWNOUT_V},
            batt, "v_min")
    brown = _num(s, "SystemStats/BrownedOut")
    if brown is not None:
        add("Browned out", bool(brown > 0), "", "fault" if brown > 0 else "ok",
            signal="SystemStats/BrownedOut", column="v_max")
    if (peak := _num(s, "StatorCurrent")) is not None:
        add("Peak motor current", peak, "A", "idle", signal="StatorCurrent", column="v_max")
    total_sig = "RealOutputs/Robot Total Current Amps"
    total = _num(s, total_sig)
    if total is None:
        total_sig = "PowerDistribution/TotalCurrent"
        total = _num(s, total_sig)
    if total is not None:
        add("Peak total draw", total, "A", "idle", signal=total_sig, column="v_max")
    if (watts := _num(s, "RealOutputs/Robot Total Power Watts")) is not None:
        add("Peak power", round(watts / 1000, 4), "kW", "idle",
            signal="RealOutputs/Robot Total Power Watts", column="v_max")
    if (hot := _num(s, "DeviceTemp")) is not None:
        add("Hottest motor", hot, "°C", "idle", signal="DeviceTemp", column="v_max")
    can = _mean(s, "SystemStats/CANBus/Utilization")
    can_hi = _num(s, "SystemStats/CANBus/Utilization")
    if can is not None:
        scale = 100 if (can_hi or can) <= 1.0 else 1
        pct = round(can * scale, 4)
        add("CAN bus", pct, "%", "warn" if pct >= 70 else "ok",
            {"peak_pct": round((can_hi or can) * scale, 4)},
            "SystemStats/CANBus/Utilization", "v_avg")
    errs = sum(_num(s, n) or 0.0 for n in ("SystemStats/CANBus/ReceiveErrorCount",
                                           "SystemStats/CANBus/TransmitErrorCount",
                                           "SystemStats/CANBus/OffCount"))
    if errs:
        add("CAN errors", errs, "", "warn")
    loop = _mean(s, "RealOutputs/LoggedRobot/FullCycleMS")
    if loop is not None:
        add("Loop time", loop, "ms", "warn" if loop > LOOP_PERIOD_MS else "ok",
            {"worst_ms": _num(s, "RealOutputs/LoggedRobot/FullCycleMS"),
             "budget_ms": LOOP_PERIOD_MS}, "RealOutputs/LoggedRobot/FullCycleMS", "v_avg")
    if (cpu := _num(s, "SystemStats/CPUTempCelsius")) is not None:
        add("roboRIO CPU", cpu, "°C", "idle", signal="SystemStats/CPUTempCelsius",
            column="v_max")

    meta = _rows("""SELECT source_name AS name, duration_s, match_key, started_at
                    FROM log_session WHERE id = ?""", (s,))[0]
    n = connection().fetchone("SELECT COUNT(*) n FROM fault_event WHERE session_id = ? AND sticky = 1",
                    (s,))["n"]
    return {"args": args, "session": meta, "vitals": vit, "sticky_fault_count": n}


def list_signals(session_uid: str, contains: str | None = None) -> dict[str, Any]:
    args = {"session_uid": session_uid, "contains": contains}
    s = _session_id(session_uid)
    if s is None:
        return _missing(args)
    rows = _rows(
        """SELECT d.device_type, d.can_id, d.label AS device_label, sg.name AS signal,
                  sg.unit, se.n_stored
           FROM series se JOIN signal sg ON sg.id = se.signal_id
           JOIN device d ON d.id = se.device_id
           WHERE se.session_id = ? AND (? IS NULL OR sg.name LIKE '%' || ? || '%')
           ORDER BY sg.name, d.device_type, d.can_id""", (s, contains, contains))
    rows, truncated = _cap(rows)
    return {"args": args, "signals": rows, "truncated": truncated}


def series_stats(session_uid: str, signal: str, device_type: str | None = None,
                 can_id: int | None = None) -> dict[str, Any]:
    args = {"session_uid": session_uid, "signal": signal, "device_type": device_type,
            "can_id": can_id}
    s = _session_id(session_uid)
    if s is None:
        return _missing(args)
    rows = _rows(
        """SELECT d.device_type, d.can_id, d.label AS device_label,
                  se.v_min AS min, se.v_max AS max, se.v_mean AS mean, se.v_last AS last,
                  se.n_stored
           FROM series se JOIN signal sg ON sg.id = se.signal_id
           JOIN device d ON d.id = se.device_id
           WHERE se.session_id = ? AND sg.name = ?
             AND (? IS NULL OR d.device_type = ?) AND (? IS NULL OR d.can_id = ?)
           ORDER BY d.device_type, d.can_id""",
        (s, signal, device_type, device_type, can_id, can_id))
    rows, truncated = _cap(rows)
    return {"args": args, "devices": rows, "truncated": truncated}


def series_1s(session_uid: str, signal: str, device_type: str, can_id: int,
              column: str = "v_max", max_points: int = 120) -> dict[str, Any]:
    args = {"session_uid": session_uid, "signal": signal, "device_type": device_type,
            "can_id": can_id, "column": column, "max_points": max_points}
    if column not in ("v_min", "v_max", "v_avg"):
        return {"args": args, "error": "column must be v_min, v_max or v_avg"}
    s = _session_id(session_uid)
    if s is None:
        return _missing(args)
    max_points = max(2, min(int(max_points), 500))
    rows = _rows(
        f"""SELECT r.t_s, r.{column} AS v FROM samples.sample_1s r
            JOIN series se ON se.id = r.series_id
            JOIN signal sg ON sg.id = se.signal_id
            JOIN device d ON d.id = se.device_id
            WHERE se.session_id = ? AND sg.name = ? AND d.device_type = ? AND d.can_id = ?
            ORDER BY r.t_s""", (s, signal, device_type, can_id))
    pts = [[r["t_s"], r["v"]] for r in rows if r["v"] is not None]
    if len(pts) > max_points:   # even decimation keeps the dip that matters
        step = (len(pts) - 1) / (max_points - 1)
        pts = [pts[int(round(i * step))] for i in range(max_points)]
    return {"args": args, "points": pts, "n_seconds": len(rows)}


def faults(session_uid: str) -> dict[str, Any]:
    args = {"session_uid": session_uid}
    s = _session_id(session_uid)
    if s is None:
        return _missing(args)
    rows = _rows(
        """SELECT d.device_type, d.can_id, d.label AS device_label, sg.name AS signal,
                  f.sticky, f.t_ms_start, f.t_ms_end
           FROM fault_event f JOIN signal sg ON sg.id = f.signal_id
           JOIN device d ON d.id = f.device_id
           WHERE f.session_id = ?""", (s,))

    def rank(r):
        n = r["signal"]
        # Ties (latches in the same millisecond) by device and signal, never by
        # row order: home's SQL Server must give the same order (R1 parity).
        return (0 if r["sticky"] else 1,
                FAULT_PRIORITY.index(n) if n in FAULT_PRIORITY else 99, r["t_ms_start"],
                r["device_type"], r["can_id"], n)

    # A ...Field signal is a bitfield summary of the other flags, never a fault
    # (logs imported before classify() knew that still carry it).
    rows = sorted((r for r in rows if not r["signal"].endswith("Field")), key=rank)
    # Grouped as the pit board groups them (diagnostics.faults()): a model
    # that has to count rows itself is computing a figure, and gets rejected.
    groups: dict[str, dict] = {}
    for r in rows:
        if not r["sticky"]:
            continue
        g = groups.setdefault(r["signal"], {
            "fault": r["signal"].replace("StickyFault_", ""),
            "status": "fault" if r["signal"] in FAULT_PRIORITY[:FAULT_RANKS] else "warn",
            "n_devices": 0, "devices": []})
        g["n_devices"] += 1
        g["devices"].append(r["device_label"] or f"{r['device_type']} {r['can_id']}")
    per_device: dict[str, dict] = {}
    for r in rows:
        if r["sticky"]:
            name = r["device_label"] or f"{r['device_type']} {r['can_id']}"
            d = per_device.setdefault(name, {"device": name, "device_type": r["device_type"],
                                             "can_id": r["can_id"], "n_faults": 0,
                                             "faults": []})
            d["n_faults"] += 1
            d["faults"].append(r["signal"].replace("StickyFault_", ""))
    rows, truncated = _cap(rows)
    return {"args": args, "summary": list(groups.values()),
            "by_device": sorted(per_device.values(), key=lambda d: -d["n_faults"]),
            "faults": rows, "truncated": truncated}


# Where each log type records the robot's state (the Robot pseudo-device).
# DS/… : the Driver Station's own log (app/robot/dslog.py): what it commanded.
_ENABLED = ("DriverStation/Enabled", "RobotEnable", "DS/Enabled")
_AUTO = ("DriverStation/Autonomous", "DS/Autonomous")
_MODE = ("RobotMode",)                     # hoot: an enum label, "Disabled" / "Autonomous" / …
_FMS = ("DriverStation/FMSAttached", "DS:IsFMSAttached")


def match_phases(session_uid: str) -> dict[str, Any]:
    """
    When the robot was disabled, in autonomous, teleop or test, from the
    robot's own Driver Station state. `never_enabled` true means a pit or
    bench recording: currents and faults in it aren't match behaviour.
    """
    args = {"session_uid": session_uid}
    s = _session_id(session_uid)
    if s is None:
        return _missing(args)
    duration = connection().fetchone("SELECT duration_s FROM log_session WHERE id = ?",
                                     (s,))["duration_s"] or 0.0

    def track(names: tuple[str, ...]) -> tuple[str | None, list[tuple[float, Any]]]:
        """(signal used, [(t_s, value)]) — the value as a number, or the enum label."""
        for name in names:
            series = connection().fetchone(
                """SELECT se.id, g.value_kind FROM series se JOIN signal g ON g.id = se.signal_id
                   JOIN device d ON d.id = se.device_id
                   WHERE se.session_id = ? AND g.name = ? AND d.device_type = 'Robot'""",
                (s, name))
            if series is not None:
                pts = connection().fetchall(
                    """SELECT s.t_ms, COALESCE(e.label, s.v) AS v FROM samples.sample s
                       LEFT JOIN signal_enum e ON e.signal_id = (SELECT signal_id FROM series
                                                                  WHERE id = s.series_id)
                                              AND e.code = s.v
                       WHERE s.series_id = ? ORDER BY s.t_ms, s.ord""", (series["id"],))
                if pts:
                    return name, [(r["t_ms"] / 1000.0, r["v"]) for r in pts]
                # No change points: the value never moved and lives in session_constant.
            const = connection().fetchone(
                """SELECT sc.v, sc.v_text FROM session_constant sc
                   JOIN signal g ON g.id = sc.signal_id JOIN device d ON d.id = sc.device_id
                   WHERE sc.session_id = ? AND g.name = ? AND d.device_type = 'Robot'""",
                (s, name))
            if const is not None:
                return name, [(0.0, const["v_text"] if const["v_text"] is not None else const["v"])]
        return None, []

    def truthy(v) -> bool:
        if isinstance(v, str):
            return v.strip().lower() not in ("", "0", "false", "disabled")
        return bool(v)

    mode_sig, mode = track(_MODE)
    en_sig, enabled = track(_ENABLED)
    auto_sig, auto = track(_AUTO)
    fms_sig, fms = track(_FMS)
    if not mode and not enabled:
        return {"args": args, "phases": None, "never_enabled": None,
                "note": "this log doesn't record the robot's enable state"}

    # A change point list per phase: from RobotMode's labels, else enabled × autonomous.
    times = sorted({t for t, _ in mode + enabled + auto} | {0.0})

    def at(points, t, default=None):
        v = default
        for pt, pv in points:
            if pt > t:
                break
            v = pv
        return v

    def phase(t: float) -> str:
        if mode:
            label = str(at(mode, t, "Disabled")).lower()
            for name in ("autonomous", "teleop", "test"):
                if name in label:
                    return {"autonomous": "auto"}.get(name, name)
            if "disabled" in label or not truthy(at(enabled, t, 0)):
                return "disabled"
        if not truthy(at(enabled, t, 0)):
            return "disabled"
        return "auto" if truthy(at(auto, t, 0)) else "teleop"

    phases: list[dict] = []
    for i, t in enumerate(times):
        end = times[i + 1] if i + 1 < len(times) else max(duration, t)
        ph = phase(t)
        if phases and phases[-1]["phase"] == ph:
            phases[-1]["end_s"] = round(end, 1)
        else:
            phases.append({"phase": ph, "start_s": round(t, 1), "end_s": round(end, 1)})
    totals = {k: 0.0 for k in ("disabled", "auto", "teleop", "test")}
    for ph in phases:
        totals[ph["phase"]] = totals.get(ph["phase"], 0.0) + ph["end_s"] - ph["start_s"]
    phases, truncated = _cap(phases)
    return {"args": args, "never_enabled": totals["auto"] + totals["teleop"] + totals["test"] == 0,
            "auto_s": round(totals["auto"], 1), "teleop_s": round(totals["teleop"], 1),
            "test_s": round(totals["test"], 1), "disabled_s": round(totals["disabled"], 1),
            "fms_attached": any(truthy(v) for _t, v in fms) if fms else None,
            "phases": phases, "truncated": truncated,
            "signals": [x for x in (mode_sig, en_sig, auto_sig, fms_sig) if x]}


def anomalies(session_uid: str) -> dict[str, Any]:
    """
    What isn't normal in this log against this robot's own earlier logs
    (app/robot/anomaly.py): devices missing from the bus, motors on the bus
    but never driven while enabled, values beyond their usual range,
    configuration (firmware, inversion) changed, faults latched for the first
    time. Exact figures, computed by code.
    """
    args = {"session_uid": session_uid}
    if _session_id(session_uid) is None:
        return _missing(args)
    from app.robot import anomaly
    got = anomaly.find(connection(), session_uid, match_phases)
    if "error" in got:
        return {"args": args, **got}
    rows, truncated = _cap(got["anomalies"])
    return {"args": args, "bus": got["bus"], "history_logs": got["history_logs"],
            "enabled_s": got["enabled_s"], "anomalies": rows, "truncated": truncated,
            "note": got["note"], "wear_note": got.get("wear_note")}


def wear(session_uid: str, device_type: str | None = None,
         can_id: int | None = None) -> dict[str, Any]:
    """
    Each motor's trend across this robot's logs up to this one
    (app/robot/wear.py): current needed per unit of speed, heat rise and live
    faults against the other motors in the same log. `warnings` are the
    motors getting worse; `trends` every measure's per-log values (newest
    last, at most 10), for "is anything wearing out?" and to draw the trend.
    """
    args = {"session_uid": session_uid, "device_type": device_type, "can_id": can_id}
    if _session_id(session_uid) is None:
        return _missing(args)
    from app.robot import wear as worn
    got = worn.find(connection(), session_uid, device_type, can_id)
    if "error" in got:
        return {"args": args, **got}
    trends, truncated = _cap(got["trends"])
    return {"args": args, "bus": got["bus"], "logs": got["logs"],
            "warnings": got["warnings"], "trends": trends, "truncated": truncated,
            "note": got["note"]}


def subsystems(session_uid: str) -> dict[str, Any]:
    args = {"session_uid": session_uid}
    s = _session_id(session_uid)
    if s is None:
        return _missing(args)
    found: dict[str, dict] = {}
    for r in _rows("""SELECT sg.name, MAX(se.v_max) AS v_max FROM series se
                      JOIN signal sg ON sg.id = se.signal_id
                      WHERE se.session_id = ? AND sg.name LIKE 'RealOutputs/%'
                      GROUP BY sg.name""", (s,)):
        name = r["name"][len("RealOutputs/"):]
        for suffix, field in _APP_SUFFIXES.items():
            if name.endswith(suffix):
                sub = name[: -len(suffix)].strip()
                if sub and "/" not in sub:
                    found.setdefault(sub, {"subsystem": sub, "stator_a": None, "supply_a": None,
                                           "pdh_a": None, "temp_f": None, "status": "idle",
                                           "note": None})[field] = r["v_max"]
                break
    flagged: dict[str, str] = {}
    for r in connection().fetchall(
            """SELECT DISTINCT d.subsystem, sg.name FROM fault_event f
               JOIN device d ON d.id = f.device_id JOIN signal sg ON sg.id = f.signal_id
               WHERE f.session_id = ? AND f.sticky = 1
                 AND d.subsystem IS NOT NULL AND d.subsystem != ''""", (s,)):
        flagged.setdefault(r["subsystem"], r["name"].replace("StickyFault_", ""))
    for sub in found.values():
        if sub["subsystem"] in flagged:
            sub["status"], sub["note"] = "warn", flagged[sub["subsystem"]]
        elif sub["stator_a"] is not None or sub["temp_f"] is not None:
            sub["status"] = "ok"
    return {"args": args, "subsystems": sorted(found.values(), key=lambda x: x["subsystem"])}


def compare_sessions(session_uids: list[str], signal: str, device_type: str | None = None,
                     can_id: int | None = None) -> dict[str, Any]:
    args = {"session_uids": session_uids, "signal": signal, "device_type": device_type,
            "can_id": can_id}
    out = []
    for uid in list(session_uids)[:10]:
        rows = series_stats(uid, signal, device_type, can_id).get("devices", [])
        out.append({"session_uid": uid, "devices": rows[:20],
                    "min": min((r["min"] for r in rows if r["min"] is not None), default=None),
                    "max": max((r["max"] for r in rows if r["max"] is not None), default=None)})
    return {"args": args, "sessions": out, "truncated": len(session_uids) > 10}


def _our_team() -> str:
    try:
        from app.config import config
        return str(config.active_team.number)
    except Exception:                 # no config (the --mcp server): the team
        return "3937"


def _event_key() -> str:
    try:
        from app.nexus import settings as nexus_settings
        return nexus_settings.load().get("event_key") or ""
    except Exception:
        return ""


MATCH_WINDOW_MS = 15 * 60 * 1000      # a log within 15 min of a match's start is that match


def match_context(session_uid: str) -> dict[str, Any]:
    args = {"session_uid": session_uid}
    s = _session_id(session_uid)
    if s is None:
        return _missing(args)
    meta = connection().fetchone("SELECT match_key, started_at FROM log_session WHERE id = ?",
                                 (s,))
    team = _our_team()
    event = _event_key()
    row, how = None, None
    if meta["match_key"]:
        row = connection().fetchone(
            """SELECT uid, data FROM tba_match WHERE match_key = ?
               ORDER BY (event_key = ?) DESC, actual_ms DESC LIMIT 1""",
            (meta["match_key"].strip().lower(), event))
        how = "tagged" if row else None
    if row is None and meta["started_at"]:
        from datetime import datetime
        try:
            # A log's start is the machine's local time (parsed from its name).
            start_ms = int(datetime.fromisoformat(meta["started_at"]).timestamp() * 1000)
        except ValueError:
            start_ms = None
        if start_ms is not None:
            row = connection().fetchone(
                """SELECT uid, data FROM tba_match WHERE actual_ms IS NOT NULL
                     AND abs(actual_ms - ?) <= ? ORDER BY abs(actual_ms - ?) LIMIT 1""",
                (start_ms, MATCH_WINDOW_MS, start_ms))
            how = "by time" if row else None
    if row is None:
        return {"args": args, "match": None, "how": None, "team": team,
                "note": "no TBA match for this log (untagged, or not in tba_match yet)"}
    d = json.loads(row["data"])
    red = [str(t) for t in d.get("red_teams") or []]
    blue = [str(t) for t in d.get("blue_teams") or []]
    ours = "red" if team in red else "blue" if team in blue else None
    match = {"match_key": row["uid"], "event_key": d.get("event_key"),
             "comp_level": d.get("comp_level"), "match_number": d.get("match_number"),
             "set_number": d.get("set_number"), "red_teams": red, "blue_teams": blue,
             "red_score": d.get("red_score"), "blue_score": d.get("blue_score"),
             "winning_alliance": d.get("winning_alliance") or None,
             "actual_time": d.get("actual_time"), "our_alliance": ours}
    if ours:
        match["partners"] = [t for t in (red if ours == "red" else blue) if t != team]
        match["opponents"] = blue if ours == "red" else red
        w = d.get("winning_alliance")
        match["result"] = None if d.get("red_score") is None else (
            "tie" if not w else "won" if w == ours else "lost")
    return {"args": args, "match": match, "how": how, "team": team}


def incidents(session_uid: str) -> dict[str, Any]:
    """
    The moments this log's recording went wrong, as a CSA reads them
    (app/robot/incidents.py): every log recorded with it (the AdvantageKit
    log, each CAN bus's hoot, the Driver Station's log) on one clock, their
    events grouped into incidents, and incidents that are the same problem
    again grouped into issues, each with its worst moment's readings.
    """
    args = {"session_uid": session_uid}
    if _session_id(session_uid) is None:
        return _missing(args)
    from app.robot import incidents as inc
    got = inc.build(connection(), session_uid, match_phases)
    if "error" in got:
        return {"args": args, **got}
    by_id = {i["id"]: i for i in got["incidents"]}
    try:          # new-or-recurring is extra: it must never cost the incidents
        hist = inc.history(connection(), session_uid, match_phases) if got["issues"] else {}
    except Exception:
        hist = {}
    issues = []
    for it in got["issues"][:MAX_ISSUES]:
        worst = by_id[it["worst"]]
        m = inc.moment(connection(), session_uid, worst["start_s"], MOMENT_S, match_phases)
        issues.append({**{k: it.get(k) for k in ("id", "primary", "severity", "count", "at",
                                                  "phases", "kinds", "devices", "buses",
                                                  "longest_s", "figures")},
                       "worst": {k: worst[k] for k in ("id", "at", "phase", "start_s", "end_s",
                                                       "events")},
                       "readings": m.get("readings") or {},
                       **({"before": b} if (b := inc.before(hist, it["primary"])) else {})})
    return {"args": args, "logs": got["logs"], "issues": issues,
            "recording_kinds": got.get("problems") or [],
            "n_incidents": len(got["incidents"]), "n_events": got["n_events"],
            "truncated": len(got["issues"]) > MAX_ISSUES}


MAX_ISSUES = 10
MOMENT_S = 3.0


def moment(session_uid: str, at_s: float, span_s: float = MOMENT_S) -> dict[str, Any]:
    """What every log of the recording read around one moment (seconds from the
    recording's start, as `incidents` gives them): battery, current, CAN,
    loop, comms, the hardest-working motors."""
    args = {"session_uid": session_uid, "at_s": at_s, "span_s": span_s}
    if _session_id(session_uid) is None:
        return _missing(args)
    from app.robot import incidents as inc
    got = inc.moment(connection(), session_uid, float(at_s),
                     max(0.5, min(float(span_s), 30.0)), match_phases)
    return {"args": args, **got}


def device_names() -> dict[str, Any]:
    rows = _rows("""SELECT device_type, can_id, label, subsystem FROM device
                    WHERE can_id >= 0 ORDER BY device_type, can_id""")
    rows, truncated = _cap(rows)
    return {"args": {}, "devices": rows, "truncated": truncated}


# ── the robot code, as home read it (R21, app/robot/code_map.py) ────────

_NO_MAP = ("no code map on this machine yet: home sends it once it has read the robot "
           "code")
_BUS = {"roboRIO CAN": "rio", "CANivore": "canivore"}


def code_context(session_uid: str, device_type: str | None = None, can_id: int | None = None,
                 signal: str | None = None) -> dict[str, Any]:
    """What the robot code configured for the devices in this log (or the one
    asked for), at the time the log was recorded: names, roles, followers,
    current limits, inversion, intent, each with its file:line at a commit."""
    args = {"session_uid": session_uid, "device_type": device_type, "can_id": can_id,
            "signal": signal}
    s = _session_id(session_uid)
    if s is None:
        return _missing(args)
    from app.robot import code_map
    from app.robot.incidents import bus_of
    conn = connection()
    if not code_map.available(conn):
        return {"args": args, "facts": [], "note": _NO_MAP}
    code = code_map.code_for(conn, s)
    if code is None or code["season"] is None:
        return {"args": args, "facts": [],
                "note": "no code map covers this log's season" if code else
                        "this log has no start time to match the code by"}
    me = conn.fetchone("SELECT source_name FROM log_session WHERE id = ?", (s,))
    bus = _BUS.get(bus_of(me["source_name"] if me else None))
    devices = None
    if device_type is None and can_id is None and signal is None:
        devices = {(r["device_type"], r["can_id"]) for r in conn.fetchall(
            """SELECT DISTINCT d.device_type, d.can_id FROM series se
               JOIN device d ON d.id = se.device_id
               WHERE se.session_id = ? AND d.can_id >= 0""", (s,))}
    rows = code_map.facts_at(conn, code["at"], code["season"], variant=code["variant"],
                             device_type=device_type,
                             can_id=None if can_id is None else int(can_id), signal=signal,
                             buses=(bus,) if bus else None, devices=devices)
    facts, truncated = _cap([code_map.fact_row(r) for r in rows])
    how = ("matched by the log's Git SHA" if code["matched_by"] == "sha" else
           "matched by time (rough): the code as of the log's start; logs carry no Git SHA "
           "yet. firm true = held on every branch in the week before it changed ('per the "
           "code'); false = 'likely, per the code near that date'")
    robot = (f"robot {code['variant']} (serial {code['serial']})" if code["variant"] else
             "robot not told apart: facts for both comp and practice are marked by variant")
    return {"args": args,
            "code": {"season": code["season"], "at": code["at"],
                     "matched_by": code["matched_by"], "sha": code["sha"],
                     "variant": code["variant"], "how": how, "robot": robot},
            "facts": facts, "truncated": truncated}


def code_notes(season: int | None = None, subject: str | None = None) -> dict[str, Any]:
    """Home's overnight review: notes tying a line of robot code to what the logs
    showed, each with its code cites and log evidence. Drafts for the
    programmers, rated by the crew."""
    args = {"season": season, "subject": subject}
    from app.robot import code_map
    rows = code_map.notes(connection(), season=None if season is None else int(season),
                          subject=subject, limit=MAX_ROWS + 1)
    out = []
    for r in rows:
        data = json.loads(r["data"] or "{}")
        out.append({"uid": r["uid"], "season": r["season"], "kind": r["kind"],
                    "subject": r["subject"], "title": r["title"], "claim": r["claim"],
                    "code_cites": data.get("code_cites") or [],
                    "evidence": data.get("evidence") or [],
                    "crew_rating": r["rating"]})
    notes, truncated = _cap(out)
    return {"args": args, "notes": notes, "truncated": truncated,
            **({} if notes else {"note": "no overnight notes on this machine yet"})}


# ── the menu a model sees ────────────────────────────────────────────────

_UID = {"type": "string", "description": "A session uid from list_sessions."}
_SIGNAL = {"type": "string", "description": "Exact signal name, as list_signals gives it."}
_DTYPE = {"type": "string", "description": "e.g. TalonFX, CANcoder, Robot."}
_CAN = {"type": "integer", "description": "CAN id; -1 for the Robot pseudo-device."}


def _spec(name: str, description: str, props: dict, required: list[str]) -> dict:
    return {"name": name, "description": description,
            "input_schema": {"type": "object", "properties": props, "required": required}}


# Descriptions are the home server's docstrings, so a model sees the same menu.
SPECS: list[dict] = [
    _spec("list_sessions",
          "Robot log sessions, newest first. `since` is an ISO date (YYYY-MM-DD) on ingest time.",
          {"match_key": {"type": "string"}, "since": {"type": "string"},
           "limit": {"type": "integer"}}, []),
    _spec("session_overview",
          "The pit board's vitals for one session: battery, brownout, currents, temps, CAN, "
          "loop, faults.", {"session_uid": _UID}, ["session_uid"]),
    _spec("list_signals",
          "Which signals a session has, per device. `contains` filters signal names "
          "(case-insensitive).", {"session_uid": _UID, "contains": {"type": "string"}},
          ["session_uid"]),
    _spec("series_stats", "min / max / mean / last of one signal, per device.",
          {"session_uid": _UID, "signal": _SIGNAL, "device_type": _DTYPE, "can_id": _CAN},
          ["session_uid", "signal"]),
    _spec("series_1s",
          "One device's signal over time from the per-second rollup, as [t_s, value], "
          "evenly downsampled.",
          {"session_uid": _UID, "signal": _SIGNAL, "device_type": _DTYPE, "can_id": _CAN,
           "column": {"type": "string", "enum": ["v_min", "v_max", "v_avg"]},
           "max_points": {"type": "integer"}},
          ["session_uid", "signal", "device_type", "can_id"]),
    _spec("faults",
          "Fault events, sticky (latched) first, in the order a pit crew works through them. "
          "`summary` groups the latched ones by fault with a device count and a status "
          "(fault or warn, as the pit board shows them); `by_device` counts each "
          "device's latched faults.",
          {"session_uid": _UID}, ["session_uid"]),
    _spec("subsystems",
          "The team's mechanisms (from AdvantageKit signal names): peak stator/supply/PDH "
          "current, temp.", {"session_uid": _UID}, ["session_uid"]),
    _spec("compare_sessions", "The same signal's stats across several sessions, side by side.",
          {"session_uids": {"type": "array", "items": {"type": "string"}},
           "signal": _SIGNAL, "device_type": _DTYPE, "can_id": _CAN},
          ["session_uids", "signal"]),
    _spec("match_context",
          "Which TBA match a log was (the crew's match key, else the match nearest its "
          "start time), our alliance, partners, opponents, scores and result. Null when "
          "the match isn't known.", {"session_uid": _UID}, ["session_uid"]),
    _spec("anomalies",
          "What isn't normal in this log, against this robot's own earlier logs: devices "
          "missing from the CAN bus, motors on the bus but never driven while the robot was "
          "enabled (or not driven while a partner in the same subsystem was), values beyond "
          "their usual range, configuration (firmware, inversion) changed, faults latched "
          "for the first time, and motors wearing out across logs (kind wear). Exact figures "
          "with the normal range they're compared to.",
          {"session_uid": _UID}, ["session_uid"]),
    _spec("wear",
          "Is a motor wearing out? Each motor's trend across this robot's logs up to this "
          "one: stator current needed per rotor rotation-per-second at steady running "
          "(friction, binding), heat rise and live faults compared with the other motors in "
          "the same log. `warnings` lists motors getting worse (recent logs against the ones "
          "before); `trends` gives each measure's per-log values, newest last.",
          {"session_uid": _UID, "device_type": _DTYPE, "can_id": _CAN}, ["session_uid"]),
    _spec("match_phases",
          "When the robot was disabled, in autonomous, teleop or test, from its own Driver "
          "Station state: seconds in each, the timeline, whether a field (FMS) was attached. "
          "never_enabled true means a pit or bench recording, not a match.",
          {"session_uid": _UID}, ["session_uid"]),
    _spec("incidents",
          "The moments this log's recording went wrong, as a CSA reads them: every log "
          "recorded with it (AdvantageKit, each CAN bus's hoot, the Driver Station log) on "
          "one clock, events (brownouts, comms drops, CAN errors, controller reboots, code "
          "crashes and errors, config failures, stalls, watchdog) grouped into incidents, "
          "and repeats grouped into issues, each with the readings at its worst moment "
          "and `before`: how many of the robot's last recordings had the same issue "
          "(in, of, streak in a row; new true when none did).",
          {"session_uid": _UID}, ["session_uid"]),
    _spec("moment",
          "What every log of the recording read around one moment: battery voltage "
          "(roboRIO, DS, lowest controller), total current, CAN utilization, loop time, "
          "trip time and packet loss, the hardest-working motors. at_s is seconds from the "
          "recording's start, as incidents gives it.",
          {"session_uid": _UID, "at_s": {"type": "number"}, "span_s": {"type": "number"}},
          ["session_uid", "at_s"]),
    _spec("code_context",
          "What the robot code configured, at the time this log was recorded: each CAN "
          "device's name and role, which motor it follows, current limits, inversion, "
          "neutral mode, and what each subsystem is for, each with its file:line at a commit. "
          "Without device_type/can_id/signal: every device in this log. Matched to the log "
          "by time until logs carry a Git SHA (see code.how); a reading at a configured "
          "limit is the limit working.",
          {"session_uid": _UID, "device_type": _DTYPE, "can_id": _CAN, "signal": _SIGNAL},
          ["session_uid"]),
    _spec("code_notes",
          "Home's overnight review of the robot code against the logs: each note ties a code "
          "line to log evidence (intent vs behaviour, a console line's source, loop cost, a "
          "config failure, what changed at a commit). Drafts for the programmers.",
          {"season": {"type": "integer"}, "subject": {"type": "string"}}, []),
    _spec("device_names",
          "The team's CAN map: device_type, can_id, English label, subsystem (as named on "
          "the pits).", {}, []),
]

TOOLS = {
    "list_sessions": list_sessions, "session_overview": session_overview,
    "list_signals": list_signals, "series_stats": series_stats, "series_1s": series_1s,
    "faults": faults, "subsystems": subsystems, "compare_sessions": compare_sessions,
    "match_context": match_context, "device_names": device_names,
    "match_phases": match_phases, "anomalies": anomalies, "wear": wear,
    "incidents": incidents, "moment": moment,
    "code_context": code_context, "code_notes": code_notes,
}


def call(name: str, arguments: dict | None) -> dict:
    """Run one tool by name. Bad names and bad arguments are answers, not exceptions."""
    fn = TOOLS.get(name)
    if fn is None:
        return {"args": arguments or {}, "error": f"no tool {name!r}; tools: {', '.join(TOOLS)}"}
    allowed = next(t for t in SPECS if t["name"] == name)["input_schema"]["properties"]
    given = {k: v for k, v in (arguments or {}).items() if k in allowed}
    try:
        return fn(**given)
    except TypeError as e:
        return {"args": arguments or {}, "error": f"bad arguments: {e}"}
    except (ValueError, OverflowError) as e:
        return {"args": arguments or {}, "error": f"bad value: {e}"}
