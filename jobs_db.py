"""SQLite database of print jobs (logs/jobs.db). Standard library only.

Tables: jobs (one row per job), pauses (one row per pause of a job), parts (part codes and
names) and part_names (G-code names that identify a part). Written by log_server.py (POST /record
from the ESP32s: once when a job starts, once when it ends); read by the twin (Records tab).
The historic rows (key xlsx|...) were imported once from logs/Print LOg.xlsx (code removed, see
git history). The .log files and print_time_history.csv are still written as before, in parallel.

    python jobs_db.py list                     all jobs, newest first
    python jobs_db.py set-part <id> <num>      fix a part number (0 = cancelled)
    python jobs_db.py set-note <id> <text>     replace a job's note ("" clears it)
    python jobs_db.py export [file.csv]        jobs_view as CSV (default: stdout)
    python jobs_db.py parts                    part codes, names and the G-code names matched
    python jobs_db.py add-part <code> <name> <gcode name>...
                                               new part (or more G-code names for one)

Values are stored raw (unix UTC seconds, seconds, mm); formatting is the reader's job.
Job duration and printing time are computed in jobs_view, not stored twice.

Result / part number, decided once when the final record arrives (never renumbered after):
    completed  Duet "finished" and percent >= COMPLETE_PCT -> next part number (>= FIRST_NEW_PART)
    cancelled  anything else ("finished" below COMPLETE_PCT too)  -> part number 0
    review     percent unknown (G-code without filament total)    -> part number NULL (set-part)
    NULL       job still running
"""

import csv
import os
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOG_DIR = ROOT / "logs"  # gitignored
DB_FILE = Path(os.getenv("JOBS_DB", LOG_DIR / "jobs.db"))  # JOBS_DB: another file, for tests

SCHEMA_VERSION = 2
FIRST_NEW_PART = 37   # part numbers 1..36 were given by hand before this database
COMPLETE_PCT = 99.0   # job % (filament) from which a "finished" job counts as completed
MATCH_START_S = 120   # same printer + job with a start this close = same job (ESP32 reboot)
PRINTERS = ("p1", "p2")

JOB_PREFIX = re.compile(r"^\d+_\d+_[^_]+_(?:V_)?", re.IGNORECASE)  # "35_09_3DXTECH_V_"

# Statements separated by ";" + newline (run one by one, inside the caller's transaction)
SCHEMA = """
CREATE TABLE IF NOT EXISTS parts (
    code TEXT PRIMARY KEY,             -- TB BB SC LC RS RM
    name TEXT NOT NULL UNIQUE          -- Top Brace, ...
);
-- G-code names of a part: words after the "35_09_3DXTECH_V_" prefix, spaces and "-" as "_",
-- case ignored, matched longest first ("Roof_Slant_Mirror_Mirror" = old name of RS)
CREATE TABLE IF NOT EXISTS part_names (
    gcode_name TEXT PRIMARY KEY COLLATE NOCASE,
    part       TEXT NOT NULL REFERENCES parts(code) ON UPDATE CASCADE
);
CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY,
    key         TEXT NOT NULL UNIQUE,  -- ESP32 job key (base|start), or xlsx|<printer>|row<n>
    printer     TEXT NOT NULL CHECK (printer IN ('p1', 'p2')),
    job_name    TEXT,                  -- G-code file name without folders and .gcode
    part        TEXT REFERENCES parts(code) ON UPDATE CASCADE,  -- NULL = unknown
    part_number INTEGER CHECK (part_number >= 0),  -- > 0 completed, 0 cancelled, NULL running / to review
    result      TEXT CHECK (result IN ('completed', 'cancelled', 'review')),  -- NULL = running
    duet_result TEXT CHECK (duet_result IN ('finished', 'cancelled', 'aborted')),  -- as the Duet said
    start       INTEGER,               -- unix seconds
    end         INTEGER,
    duration_s  INTEGER,               -- set only when start/end are missing or inexact (xlsx)
    paused_s    INTEGER,
    extruded_mm REAL,
    filament_mm REAL,                  -- G-code total (job.file.filament)
    percent     REAL,                  -- extruded / G-code total, 0-100
    mid_print   INTEGER NOT NULL DEFAULT 0 CHECK (mid_print IN (0, 1)),  -- tracked from mid-print: pauses/extruded partial
    notes       TEXT,
    updated     INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS pauses (
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    t      INTEGER NOT NULL,           -- unix seconds, pause start
    z      REAL,                       -- belt Z, mm
    pct    REAL,                       -- job % (filament) at the pause
    secs   INTEGER,                    -- duration, NULL = still paused
    reason TEXT,                       -- Duet replies before the pause
    PRIMARY KEY (job_id, t)
) WITHOUT ROWID;
CREATE UNIQUE INDEX IF NOT EXISTS jobs_part_number ON jobs(part_number) WHERE part_number > 0;
CREATE INDEX IF NOT EXISTS jobs_start ON jobs(start);
CREATE INDEX IF NOT EXISTS jobs_part ON jobs(part);
DROP VIEW IF EXISTS jobs_view;
CREATE VIEW jobs_view AS
SELECT j.*, p.name AS part_name,
       COALESCE(j.duration_s, j.end - j.start) AS job_duration_s,
       COALESCE(j.duration_s, j.end - j.start) - COALESCE(j.paused_s, 0) AS printing_s
FROM jobs j LEFT JOIN parts p ON p.code = j.part;
INSERT OR IGNORE INTO parts (code, name) VALUES
    ('TB', 'Top Brace'), ('BB', 'Bottom Brace'), ('SC', 'Short Side Column'), ('LC', 'Column'),
    ('RS', 'Roof Slant'), ('RM', 'Roof Slant Mirror');
INSERT OR IGNORE INTO part_names (gcode_name, part) VALUES
    ('Top_Brace', 'TB'), ('Bottom_Brace', 'BB'), ('Short_Side_Column', 'SC'), ('Column', 'LC'),
    ('Roof_Slant', 'RS'), ('Roof_Slant_Mirror_Mirror', 'RS'), ('Roof_Slant_Mirror', 'RM')
"""

# v1 -> v2: "source" dropped, pauses JSON -> pauses table, part "?" -> NULL, parts tables + CHECKs
MIGRATE_V1 = """
DROP VIEW IF EXISTS jobs_view;
ALTER TABLE jobs RENAME TO jobs_v1;
DROP INDEX IF EXISTS jobs_part_number;
DROP INDEX IF EXISTS jobs_start
""" + ";" + SCHEMA + """;
INSERT INTO jobs (id, key, printer, job_name, part, part_number, result, duet_result, start, end,
                  duration_s, paused_s, extruded_mm, filament_mm, percent, mid_print, notes, updated)
SELECT id, key, printer, job_name, NULLIF(part, '?'), part_number, result, duet_result, start, end,
       duration_s, paused_s, extruded_mm, filament_mm, percent, mid_print, notes, updated
FROM jobs_v1;
INSERT OR IGNORE INTO pauses (job_id, t, z, pct, secs, reason)
SELECT j.id, json_extract(p.value, '$.t'), json_extract(p.value, '$.z'), json_extract(p.value, '$.pct'),
       json_extract(p.value, '$.secs'), NULLIF(json_extract(p.value, '$.reason'), '')
FROM jobs_v1 j, json_each(j.pauses) p
WHERE json_valid(j.pauses) AND json_extract(p.value, '$.t') IS NOT NULL;
DROP TABLE jobs_v1
"""


def _run(conn: sqlite3.Connection, script: str) -> None:
    for stmt in script.split(";\n"):
        if stmt.strip():
            conn.execute(stmt)


# ============================ Connection ============================
def connect(readonly: bool = False) -> sqlite3.Connection:
    """Writer: creates/migrates the schema. Reader (the twin): read-only, None-safe for callers
    that check DB_FILE.exists() first."""
    if readonly:
        conn = sqlite3.connect(f"file:{DB_FILE.as_posix()}?mode=ro", uri=True, timeout=5)
    else:
        LOG_DIR.mkdir(exist_ok=True)
        conn = sqlite3.connect(DB_FILE, timeout=10, isolation_level=None)  # explicit BEGINs
        conn.execute("PRAGMA journal_mode=WAL")  # the twin reads while the log server writes
        if conn.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
            _migrate(conn)
        conn.execute("PRAGMA foreign_keys=ON")
    conn.row_factory = sqlite3.Row
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Create (empty file) or upgrade the schema, in one transaction; foreign keys are off on a
    new connection, so the old jobs table can be rebuilt. Another writer may have done it while
    this one waited for the lock: the version is read again inside the transaction."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            _run(conn, SCHEMA)
        elif version == 1:
            _run(conn, MIGRATE_V1)
        if version < SCHEMA_VERSION:
            bad = conn.execute("PRAGMA foreign_key_check").fetchall()
            if bad:
                raise sqlite3.IntegrityError(f"foreign key errors after migration: {bad[:5]}")
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


# ============================ Rules ============================
def job_stem(job: str) -> str:
    """"0:/gcodes/UofL/09/My part.gcode" -> "My part"."""
    name = str(job).replace("\\", "/").rsplit("/", 1)[-1]
    return name[:-6] if name.lower().endswith(".gcode") else name


def part_code(conn: sqlite3.Connection, job: str) -> str | None:
    """Part code from the job name (None if no G-code name in part_names matches).
        35_09_3DXTECH_V_Top Brace Squared - recess support 10-15 -> TB
        35_09_3DXTECH_V_Roof Slant Mirror- support base - 11-18 -> RM
    """
    name = JOB_PREFIX.sub("", job_stem(job).strip())
    norm = "_" + re.sub(r"[\s_-]+", "_", name).strip("_").lower() + "_"
    for words, code in conn.execute(
            "SELECT gcode_name, part FROM part_names ORDER BY LENGTH(gcode_name) DESC"):
        if f"_{words.lower()}_" in norm:
            return code
    return None


def classify(duet_result: str | None, percent: float | None) -> str:
    if duet_result != "finished":
        return "cancelled"
    if percent is None:
        return "review"
    return "completed" if percent >= COMPLETE_PCT else "cancelled"


def next_part_number(conn: sqlite3.Connection) -> int:
    top = conn.execute("SELECT MAX(part_number) FROM jobs").fetchone()[0] or 0
    return max(FIRST_NEW_PART, top + 1)


def _num(v, cast=float):
    return None if v is None else cast(v)


# ============================ ESP32 records ============================
def insert_record(rec: dict) -> dict:
    """Upsert one ESP32 job record (POST /record). end == null = job started/running.
    Returns {"id", "result", "part_number"}."""
    printer, key = str(rec["printer"]), str(rec["key"])
    if printer not in PRINTERS:
        raise ValueError(f"bad printer {printer!r}")
    if not key:
        raise ValueError("empty key")
    job = job_stem(rec["job"])
    start = int(rec["start"])
    end = _num(rec.get("end"), int)
    final = end is not None
    pauses = rec.get("pauses") or []
    if not isinstance(pauses, list):
        raise ValueError("pauses must be a list")
    fields = {
        "key": key, "printer": printer, "job_name": job,
        "duet_result": rec.get("result") if final else None,
        "start": start, "end": end,
        "paused_s": _num(rec.get("paused_s"), int),
        "extruded_mm": _num(rec.get("extruded_mm")),
        "filament_mm": _num(rec.get("filament_mm")),
        "percent": _num(rec.get("percent")),
        "mid_print": 1 if rec.get("mid_print") else 0,
        "updated": int(time.time()),
    }
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        fields["part"] = part_code(conn, job)
        row = conn.execute("SELECT * FROM jobs WHERE key = ?", (key,)).fetchone()
        if row is None:
            # Same print under a new key: the ESP32 restarted mid-print and recomputed the start
            # as now - job.duration (which leaves out pauses, so it can move by hours). One job
            # per printer at a time: its running row, or a row with nearly the same start.
            row = conn.execute(
                "SELECT * FROM jobs WHERE printer = ? AND job_name = ? "
                "AND (result IS NULL OR ABS(start - ?) <= ?) ORDER BY id DESC LIMIT 1",
                (printer, job, start, MATCH_START_S)).fetchone()
        if row is not None and row["result"] is not None and not final:
            conn.execute("ROLLBACK")  # late "running" record for a job already closed
            return {"id": row["id"], "result": row["result"], "part_number": row["part_number"]}
        if row is not None:
            fields["mid_print"] |= row["mid_print"]
            fields["start"] = min(start, row["start"])  # the first one saw the real start
            fields["notes"] = row["notes"]
        # Running rows of this printer for another job never got their end record
        stale = conn.execute(
            "SELECT id, notes FROM jobs WHERE printer = ? AND result IS NULL "
            "AND id != ?", (printer, row["id"] if row is not None else -1)).fetchall()
        for s in stale:
            note = ((s["notes"] or "") + "\nend record not received").strip()
            conn.execute("UPDATE jobs SET result = 'review', notes = ?, updated = ? WHERE id = ?",
                         (note, int(time.time()), s["id"]))
        if final and (row is None or row["result"] is None):
            result = classify(fields["duet_result"], fields["percent"])
            fields["result"] = result
            fields["part_number"] = (next_part_number(conn) if result == "completed"
                                     else 0 if result == "cancelled" else None)
        elif row is not None:  # never renumbered: keep what's there (maybe set by hand)
            fields["result"] = row["result"]
            fields["part_number"] = row["part_number"]
        else:
            fields["result"] = fields["part_number"] = None
        cols = list(fields)
        if row is None:
            cur = conn.execute(
                f"INSERT INTO jobs ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                [fields[c] for c in cols])
            job_id = cur.lastrowid
        else:
            # Missing values never erase stored ones
            cols = [c for c in cols if fields[c] is not None or c in ("result", "part_number")]
            job_id = row["id"]
            conn.execute(f"UPDATE jobs SET {', '.join(c + ' = ?' for c in cols)} WHERE id = ?",
                         [fields[c] for c in cols] + [job_id])
        # Pauses merged by start time: after an ESP32 reboot the record only has the new ones
        for pz in pauses:
            if not isinstance(pz, dict) or pz.get("t") is None:
                continue
            conn.execute(
                "INSERT INTO pauses (job_id, t, z, pct, secs, reason) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(job_id, t) DO UPDATE SET z = COALESCE(excluded.z, z), "
                "pct = COALESCE(excluded.pct, pct), secs = COALESCE(excluded.secs, secs), "
                "reason = COALESCE(excluded.reason, reason)",
                (job_id, int(pz["t"]), _num(pz.get("z")), _num(pz.get("pct")),
                 _num(pz.get("secs"), int), pz.get("reason") or None))
        # Pause time = the stored pauses' total if larger: after an ESP32 reboot its paused_s
        # only counts the pauses since then (the earlier ones may have been added by hand)
        conn.execute("UPDATE jobs SET paused_s = MAX(COALESCE(paused_s, 0), "
                     "(SELECT COALESCE(SUM(secs), 0) FROM pauses WHERE job_id = ?)) WHERE id = ?",
                     (job_id, job_id))
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return {"id": job_id, "result": fields["result"], "part_number": fields["part_number"]}


# ============================ Reading ============================
def read_jobs(conn: sqlite3.Connection) -> list[dict]:
    """jobs_view rows (+ part_name, durations), each with its "pauses" list."""
    pauses = {}
    for p in conn.execute("SELECT * FROM pauses ORDER BY job_id, t"):
        pauses.setdefault(p["job_id"], []).append(
            {"t": p["t"], "z": p["z"], "pct": p["pct"], "secs": p["secs"], "reason": p["reason"] or ""})
    rows = conn.execute(
        "SELECT * FROM jobs_view ORDER BY COALESCE(start, end) DESC, id DESC").fetchall()
    return [dict(r, pauses=pauses.get(r["id"], [])) for r in rows]


EXPORT_COLS = ["id", "part_number", "printer", "part", "job_name", "result", "duet_result",
               "start", "end", "job_duration_s", "printing_s", "paused_s", "extruded_mm",
               "filament_mm", "percent", "mid_print", "pauses", "notes"]


def fmt_time(t) -> str:
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M") if t is not None else ""


def write_csv(jobs: list[dict], f) -> None:
    """Export: unix times as local "YYYY-MM-DD HH:MM", durations in hours (Excel-friendly)."""
    w = csv.writer(f)
    w.writerow(EXPORT_COLS[:7] + ["start", "end", "job_duration_h", "printing_h", "paused_h",
                                  "filament_m", "gcode_filament_m", "percent", "mid_print",
                                  "pauses", "notes"])
    h = lambda s: "" if s is None else f"{s / 3600:.2f}"  # noqa: E731
    m = lambda mm: "" if mm is None else f"{mm / 1000:.2f}"  # noqa: E731
    for j in jobs:
        w.writerow([j[c] if j[c] is not None else "" for c in EXPORT_COLS[:7]] + [
            fmt_time(j["start"]), fmt_time(j["end"]), h(j["job_duration_s"]), h(j["printing_s"]),
            h(j["paused_s"]), m(j["extruded_mm"]), m(j["filament_mm"]),
            "" if j["percent"] is None else f"{j['percent']:.1f}", j["mid_print"], len(j["pauses"]),
            j["notes"] or ""])


# ============================ Manual fixes ============================
def set_part(job_id: int, number: int) -> None:
    result = "completed" if number > 0 else "cancelled"
    conn = connect()
    try:
        cur = conn.execute("UPDATE jobs SET part_number = ?, result = ?, updated = ? WHERE id = ?",
                           (number, result, int(time.time()), job_id))
        if not cur.rowcount:
            raise SystemExit(f"no job with id {job_id}")
    except sqlite3.IntegrityError as e:
        raise SystemExit(f"part number {number}: {e} (already used?)")
    finally:
        conn.close()


def set_note(job_id: int, text: str) -> None:
    conn = connect()
    try:
        cur = conn.execute("UPDATE jobs SET notes = ?, updated = ? WHERE id = ?",
                           (text or None, int(time.time()), job_id))
        if not cur.rowcount:
            raise SystemExit(f"no job with id {job_id}")
    finally:
        conn.close()


def dur(s) -> str:
    if s is None:
        return "-"
    s = int(s)
    return f"{s // 86400}d {s % 86400 // 3600:02d}h {s % 3600 // 60:02d}m"


def print_list() -> None:
    conn = connect()
    try:
        jobs = read_jobs(conn)
    finally:
        conn.close()
    print(f"{'id':>4} {'no.':>4}{'pr':2} {'part':4} {'start':16} {'end':16} {'duration':>12} "
          f"{'printing':>12} {'paused':>12} {'fil. m':>8} {'%':>6} {'result':9}")
    for j in jobs:
        pct = "-" if j["percent"] is None else f"{j['percent']:.1f}"
        fil = "-" if j["extruded_mm"] is None else f"{j['extruded_mm'] / 1000:.0f}"
        pn = "-" if j["part_number"] is None else j["part_number"]
        print(f"{j['id']:>4} {pn:>4} {j['printer']:2} {j['part'] or '?':4} "
              f"{fmt_time(j['start']) or '-':16} {fmt_time(j['end']) or '-':16} "
              f"{dur(j['job_duration_s']):>12} {dur(j['printing_s']):>12} {dur(j['paused_s']):>12} "
              f"{fil:>8} {pct:>6} {j['result'] or 'running':9}"
              + ("  *mid-print" if j["mid_print"] else ""))


def print_parts() -> None:
    conn = connect()
    try:
        for p in conn.execute("SELECT code, name, (SELECT COUNT(*) FROM jobs WHERE part = code) AS n "
                              "FROM parts ORDER BY code"):
            names = [r[0] for r in conn.execute(
                "SELECT gcode_name FROM part_names WHERE part = ? ORDER BY gcode_name", (p["code"],))]
            print(f"{p['code']:4} {p['name']:20} {p['n']:>4} jobs   G-code: {', '.join(names) or '-'}")
    finally:
        conn.close()


def add_part(code: str, name: str, gcode_names: list[str]) -> None:
    """New part, or more G-code names for an existing one (its name is then left as it is)."""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT OR IGNORE INTO parts (code, name) VALUES (?, ?)", (code, name))
        for g in gcode_names:
            g = re.sub(r"[\s_-]+", "_", g).strip("_")
            conn.execute("INSERT OR REPLACE INTO part_names (gcode_name, part) VALUES (?, ?)", (g, code))
        conn.execute("COMMIT")
    except sqlite3.IntegrityError as e:
        conn.execute("ROLLBACK")
        raise SystemExit(f"cannot add {code}: {e}")
    finally:
        conn.close()
    print_parts()


# ============================ CLI ============================
def main(argv: list[str]) -> None:
    cmd = argv[0] if argv else "list"
    if cmd == "list":
        print_list()
    elif cmd == "set-part" and len(argv) == 3:
        set_part(int(argv[1]), int(argv[2]))
        print_list()
    elif cmd == "set-note" and len(argv) >= 2:
        set_note(int(argv[1]), " ".join(argv[2:]))
    elif cmd == "parts":
        print_parts()
    elif cmd == "add-part" and len(argv) >= 4:
        add_part(argv[1], argv[2], argv[3:])
    elif cmd == "export":
        conn = connect()
        try:
            jobs = read_jobs(conn)
        finally:
            conn.close()
        if len(argv) > 1:
            with open(argv[1], "w", newline="", encoding="utf-8-sig") as f:
                write_csv(jobs, f)
            print(f"{len(jobs)} jobs -> {argv[1]}")
        else:
            write_csv(jobs, sys.stdout)
    else:
        print(__doc__)
        sys.exit(2)


if __name__ == "__main__":
    main(sys.argv[1:])
