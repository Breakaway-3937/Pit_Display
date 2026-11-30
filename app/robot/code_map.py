"""
What the robot code says about the robot, as home read it (home/REQUESTS.md
R21): the map of every CAN device, signal and subsystem, line-checked against
the code at a commit, on a timeline. No Qt, no model: this is lookup.

**Home writes, pits read.** `code_version`, `code_fact` and `code_note` are
pulled-only tables (`app/db/sync/tables.py`). Home's parser reads ids, buses,
followers, limits and inversion from the Java; its big model adds names,
roles and intent; a checker opens every cited line at its commit and drops a
fact whose literal isn't there. Notes are the overnight review's drafts, each
tying a code line to log evidence. The crew rates notes here
(`code_note_feedback`, pushed), and the ratings steer home's next night.

**Which code a log ran.** Logs carry no Git SHA yet (AdvantageKit records only
`RealMetadata/ProjectName` "MyProject"; the programmers are adding `GitSHA`).
So a log is matched to the code **by time**: the facts whose
`valid_from <= start < valid_to`, start in UTC as the roboRIO names a log.
When a log does carry `GitSHA` and home knows that commit, the commit's time
is used instead (`matched_by: "sha"`). A fact's `firm` says it held on every
branch in the week before it changed ("per the code"); otherwise it's
"likely, per the code near that date", because deploys come from branches.

**Which robot.** 2026 has a comp and a practice robot whose constants differ
(`variant` comp / practice; null = both agree). The roboRIO's serial
(`SystemStats/SerialNumber`, logged by AdvantageKit) settles it when home's
map names that serial (`key = robot_serial`). Unsettled, both variants'
facts are given, each marked.

**Which season.** The newest season with facts at or before the log's year.
Seasons before 2026 have no logs; their maps are context (Ask the Pit).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

# The keys home writes (home/REQUESTS.md R21; home's pit/code/store.py).
KEYS = ("name", "role", "subsystem", "follows", "follow_opposed", "inverted",
        "neutral_mode", "stator_limit", "supply_limit", "supply_lower_limit",
        "forward_soft_limit", "reverse_soft_limit", "sensor_to_mechanism_ratio",
        "motion_magic_cruise", "update_hz", "remote_sensor", "rev_smart_limit", "intent",
        "robot_serial")
# Signals a log carries that identify the code and the robot.
SHA_SIGNALS = ("RealMetadata/GitSHA", "GitSHA", "Metadata/GitSHA")
SERIAL_SIGNALS = ("SystemStats/SerialNumber",)
# The Java tree's common prefix, cut from a cite to keep it short.
_JAVA_ROOT = "src/main/java/"


def _all(conn, sql: str, params: tuple = ()) -> list:
    """Rows from either the app's `db` or an analysis thread's `ThreadDB`."""
    if hasattr(conn, "fetchall"):
        return conn.fetchall(sql, params)
    return conn.execute(sql, params).fetchall()


def _one(conn, sql: str, params: tuple = ()):
    if hasattr(conn, "fetchone"):
        return conn.fetchone(sql, params)
    return conn.execute(sql, params).fetchone()


def _utc(text: str | None) -> datetime | None:
    """A timestamp as UTC. Logs' `started_at` are naive UTC; home's are ISO `…Z`."""
    if not text:
        return None
    try:
        t = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def available(conn) -> bool:
    """Has home's map reached this machine?"""
    return _one(conn, "SELECT 1 FROM code_fact LIMIT 1") is not None


def seasons(conn) -> list[int]:
    return [r[0] for r in _all(
        conn, "SELECT DISTINCT season FROM code_fact WHERE season IS NOT NULL ORDER BY season")]


def _season_for(conn, year: int) -> int | None:
    r = _one(conn, "SELECT MAX(season) FROM code_fact WHERE season <= ?", (year,))
    return r[0] if r and r[0] is not None else None


def _constant(conn, session_ids: list[int], names: tuple[str, ...]) -> str | None:
    if not session_ids:
        return None
    marks = ",".join("?" * len(session_ids))
    for name in names:
        r = _one(conn,
            f"""SELECT COALESCE(c.v_text, CAST(c.v AS TEXT)) FROM session_constant c
                JOIN signal s ON s.id = c.signal_id
                WHERE c.session_id IN ({marks}) AND s.name = ?
                  AND COALESCE(c.v_text, '') <> '' LIMIT 1""",
            (*session_ids, name))
        if r and r[0]:
            return str(r[0]).strip()
    return None


def _recording_ids(conn, session_id: int, started: str | None) -> list[int]:
    """This log and the ones recorded with it (±60 s): the AdvantageKit log knows
    the serial, the hoots don't."""
    ids = [session_id]
    t0 = _utc(started)
    if t0 is None:
        return ids
    for r in _all(conn, "SELECT id, started_at FROM log_session WHERE id <> ? "
                        "AND started_at IS NOT NULL", (session_id,)):
        t = _utc(r[1])
        if t is not None and abs((t - t0).total_seconds()) <= 60:
            ids.append(r[0])
    return ids


def code_for(conn, session_id: int) -> dict[str, Any] | None:
    """Which code (season, time, commit, robot) a log ran, as well as it can be
    told. None when the log has no start time."""
    me = _one(conn, "SELECT id, started_at FROM log_session WHERE id = ?",
                      (session_id,))
    if me is None:
        return None
    ids = _recording_ids(conn, me[0], me[1])
    out: dict[str, Any] = {"matched_by": "time", "at": None, "season": None, "sha": None,
                           "variant": None, "serial": _constant(conn, ids, SERIAL_SIGNALS)}
    sha = _constant(conn, ids, SHA_SIGNALS)
    if sha:
        v = _one(conn, "SELECT season, sha, committed_at FROM code_version "
                         "WHERE sha LIKE ? || '%' LIMIT 1", (sha.lower(),))
        if v is not None:
            out.update(matched_by="sha", season=v[0], sha=v[1],
                       at=_iso(_utc(v[2]) or datetime.now(timezone.utc)))
        else:
            out["sha"] = sha            # logged, but home hasn't read that commit
    if out["at"] is None:
        t = _utc(me[1])
        if t is None:
            return None
        out["at"] = _iso(t)
        out["season"] = _season_for(conn, t.year)
    if out["serial"] and out["season"] is not None:
        r = _one(conn, "SELECT variant FROM code_fact WHERE key = 'robot_serial' "
                         "AND season = ? AND upper(value) = upper(?) AND variant IS NOT NULL "
                         "LIMIT 1", (out["season"], out["serial"]))
        out["variant"] = r[0] if r else None
    return out


def _cite(r) -> str:
    path = str(r["path"] or "")
    path = path.split(_JAVA_ROOT, 1)[-1]
    return f"{path}:{r['line']}@{str(r['from_sha'] or '')[:7]}"


def fact_row(r) -> dict[str, Any]:
    """A fact as a tool returns it: what, where in the code, how sure."""
    out = {"subject": r["subject"], "key": r["key"], "value": r["value"]}
    if r["value_num"] is not None:
        out["value_num"] = round(float(r["value_num"]), 4)
    if r["unit"]:
        out["unit"] = r["unit"]
    if r["bus"]:
        out["bus"] = r["bus"]
    if r["variant"]:
        out["variant"] = r["variant"]
    if r["text"]:
        out["text"] = r["text"]
    out["cite"] = _cite(r)
    out["firm"] = bool(r["firm"])
    return out


def facts_at(conn, at: str, season: int, *, variant: str | None = None,
             device_type: str | None = None, can_id: int | None = None,
             signal: str | None = None, buses: tuple[str, ...] | None = None,
             devices: set[tuple[str, int]] | None = None) -> list:
    """The facts true of the code at `at` (UTC ISO) in `season`. `variant`
    known keeps that robot's facts and the shared ones; unknown keeps both.
    `devices` limits device facts to those (type, id) pairs (subsystem and
    signal facts always come too, unless a device or signal was asked for)."""
    rows = _all(conn,
        """SELECT * FROM code_fact WHERE season = ? AND key <> 'robot_serial'
             AND (valid_from IS NULL OR valid_from <= ?)
             AND (valid_to IS NULL OR valid_to > ?)
             AND (? IS NULL OR variant IS NULL OR variant = ?)
           ORDER BY subject_kind, device_type, can_id, bus, key, variant""",
        (season, at, at, variant, variant))
    out = []
    for r in rows:
        if device_type is not None and r["device_type"] != device_type:
            continue
        if can_id is not None and r["can_id"] != can_id:
            continue
        if signal is not None and r["signal"] != signal:
            continue
        if (device_type is not None or can_id is not None or signal is not None) \
                and r["subject_kind"] == "subsystem":
            continue
        if r["subject_kind"] == "device":
            if buses and r["bus"] and r["bus"] not in buses:
                continue
            if devices is not None and (r["device_type"], r["can_id"]) not in devices:
                continue
        out.append(r)
    return out


def _variant_rank(v: str | None) -> int:
    return {None: 0, "comp": 1}.get(v, 2)


def current_names(conn) -> dict[tuple[str, int], str]:
    """(device_type, can_id) → the code's name for it, in the newest season,
    as the code stands now. For screens; a crew label always wins over it.
    Where buses or robots disagree, the shared or comp name is taken."""
    season = _one(conn, "SELECT MAX(season) FROM code_fact")
    if not season or season[0] is None:
        return {}
    best: dict[tuple[str, int], tuple[int, str]] = {}
    for r in _all(
            conn, """SELECT device_type, can_id, value, variant FROM code_fact
               WHERE season = ? AND subject_kind = 'device' AND key = 'name'
                 AND valid_to IS NULL AND device_type IS NOT NULL AND can_id IS NOT NULL""",
            (season[0],)):
        key, rank = (r[0], int(r[1])), _variant_rank(r[3])
        if r[2] and (key not in best or rank < best[key][0]):
            best[key] = (rank, str(r[2]))
    return {k: v[1] for k, v in best.items()}


def display_name(label: str | None, names: dict, device_type: str, can_id: int) -> str:
    """A crew label, else the code's name with the id beside it (where to look),
    else the bare id."""
    if label:
        return label
    name = names.get((device_type, int(can_id)))
    return f"{name} ({device_type} {can_id})" if name else f"{device_type} {can_id}"


# ── overnight notes and the crew's ratings ───────────────────────────────

RATINGS = ("useful", "not_useful", "wrong")


def notes(conn, season: int | None = None, subject: str | None = None,
          limit: int = 50) -> list:
    return _all(conn,
        """SELECT n.*, f.rating, f.acted, f.note AS crew_note FROM code_note n
           LEFT JOIN code_note_feedback f ON f.uid = n.uid
           WHERE COALESCE(n.status, 'draft') <> 'withdrawn'
             AND (? IS NULL OR n.season = ?) AND (? IS NULL OR n.subject = ?)
           ORDER BY COALESCE(n.updated, n.updated_at) DESC LIMIT ?""",
        (season, season, subject, subject, limit))


def _feedback(conn, note_uid: str, col: str, value) -> None:
    """Set one field of the crew's verdict on a note; a trigger queues it for sync."""
    conn.execute("INSERT INTO code_note_feedback (uid) VALUES (?) ON CONFLICT (uid) DO NOTHING",
                 (note_uid,))
    conn.execute(f"UPDATE code_note_feedback SET {col} = ?, rated_at = datetime('now') "
                 "WHERE uid = ?", (value, note_uid))


def set_rating(conn, note_uid: str, rating: str | None) -> None:
    if rating is not None and rating not in RATINGS:
        raise ValueError(f"rating must be one of {RATINGS}")
    _feedback(conn, note_uid, "rating", rating)


def set_acted(conn, note_uid: str, acted: bool) -> None:
    _feedback(conn, note_uid, "acted", 1 if acted else 0)


def set_note(conn, note_uid: str, text: str | None) -> None:
    _feedback(conn, note_uid, "note", text)
