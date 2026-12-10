"""SQLite database of print jobs (logs/jobs.db). Standard library only.

One row per job. Written by log_server.py (POST /record from the ESP32s: once when a job starts,
once when it ends) and by the one-off historic import; read by the twin (Records tab).
The .log files and print_time_history.csv are still written as before, in parallel.

    python jobs_db.py list                     all jobs, newest first
    python jobs_db.py set-part <id> <num>      fix a part number (0 = cancelled)
    python jobs_db.py set-note <id> <text>     replace a job's note ("" clears it)
    python jobs_db.py export [file.csv]        jobs_view as CSV (default: stdout)
    python jobs_db.py import-xlsx [file.xlsx]  completed prints from "logs/Print LOg.xlsx",
                                               completed with logs/old logs/ (re-runnable)

Values are stored raw (unix UTC seconds, seconds, mm); formatting is the reader's job.
Job duration and printing time are computed in jobs_view, not stored twice.

Result / part number, decided once when the final record arrives (never renumbered after):
    completed  Duet "finished" and percent >= COMPLETE_PCT -> next part number (>= FIRST_NEW_PART)
    cancelled  anything else ("finished" below COMPLETE_PCT too)  -> part number 0
    review     percent unknown (G-code without filament total)    -> part number NULL (set-part)
    NULL       job still running
"""

import csv
import json
import os
import re
import sqlite3
import sys
import time
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOG_DIR = ROOT / "logs"  # gitignored
DB_FILE = Path(os.getenv("JOBS_DB", LOG_DIR / "jobs.db"))  # JOBS_DB: another file, for tests
XLSX_FILE = LOG_DIR / "Print LOg.xlsx"
OLD_LOG_DIR = LOG_DIR / "old logs"

SCHEMA_VERSION = 1
FIRST_NEW_PART = 37   # part numbers 1..36 were given by hand before this database
COMPLETE_PCT = 99.0   # job % (filament) from which a "finished" job counts as completed
MATCH_START_S = 120   # same printer + job with a start this close = same job (ESP32 reboot)
PRINTERS = ("p1", "p2")

JOB_PREFIX = re.compile(r"^\d+_\d+_[^_]+_(?:V_)?", re.IGNORECASE)  # "35_09_3DXTECH_V_"
# Longest first: "Roof_Slant_Mirror_Mirror" is the old name of "Roof_Slant"
PART_CODES = (
    ("Roof_Slant_Mirror_Mirror", "RS"),
    ("Roof_Slant_Mirror", "RM"),
    ("Roof_Slant", "RS"),
    ("Short_Side_Column", "SC"),
    ("Top_Brace", "TB"),
    ("Bottom_Brace", "BB"),
    ("Column", "LC"),
)
PART_LIST = sorted({code for _, code in PART_CODES})

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY,
    key         TEXT NOT NULL UNIQUE,  -- ESP32 job key (base|start), or xlsx|<printer>|row<n>
    printer     TEXT NOT NULL,         -- p1 | p2
    job_name    TEXT,                  -- G-code file name without folders and .gcode
    part        TEXT,                  -- TB BB SC LC RS RM (? = unknown)
    part_number INTEGER,               -- > 0 completed, 0 cancelled, NULL running / to review
    result      TEXT,                  -- completed | cancelled | review | NULL = running
    duet_result TEXT,                  -- finished | cancelled | aborted, as the Duet said
    start       INTEGER,               -- unix seconds
    end         INTEGER,
    duration_s  INTEGER,               -- set only when start/end are missing or inexact (xlsx)
    paused_s    INTEGER,
    extruded_mm REAL,
    filament_mm REAL,                  -- G-code total (job.file.filament)
    percent     REAL,                  -- extruded / G-code total, 0-100
    mid_print   INTEGER NOT NULL DEFAULT 0,  -- tracked from mid-print: pauses/extruded partial
    pauses      TEXT,                  -- JSON [{t, z, pct, secs, reason}]
    source      TEXT NOT NULL,         -- esp | xlsx
    notes       TEXT,
    updated     INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS jobs_part_number ON jobs(part_number) WHERE part_number > 0;
CREATE INDEX IF NOT EXISTS jobs_start ON jobs(start);
DROP VIEW IF EXISTS jobs_view;
CREATE VIEW jobs_view AS
SELECT *,
       COALESCE(duration_s, end - start) AS job_duration_s,
       COALESCE(duration_s, end - start) - COALESCE(paused_s, 0) AS printing_s
FROM jobs;
"""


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
            conn.executescript(SCHEMA)
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    conn.row_factory = sqlite3.Row
    return conn


# ============================ Rules ============================
def job_stem(job: str) -> str:
    """"0:/gcodes/UofL/09/My part.gcode" -> "My part"."""
    name = str(job).replace("\\", "/").rsplit("/", 1)[-1]
    return name[:-6] if name.lower().endswith(".gcode") else name


def part_code(job: str) -> str:
    """Part abbreviation from the job name ("?" if none matches).
        35_09_3DXTECH_V_Top Brace Squared - recess support 10-15 -> TB
        35_09_3DXTECH_V_Roof Slant Mirror- support base - 11-18 -> RM
    """
    name = JOB_PREFIX.sub("", job_stem(job).strip())
    norm = "_" + re.sub(r"[\s_-]+", "_", name).strip("_").lower() + "_"
    for words, code in PART_CODES:
        if f"_{words.lower()}_" in norm:
            return code
    return "?"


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
        "key": key, "printer": printer, "job_name": job, "part": part_code(job),
        "duet_result": rec.get("result") if final else None,
        "start": start, "end": end,
        "paused_s": _num(rec.get("paused_s"), int),
        "extruded_mm": _num(rec.get("extruded_mm")),
        "filament_mm": _num(rec.get("filament_mm")),
        "percent": _num(rec.get("percent")),
        "mid_print": 1 if rec.get("mid_print") else 0,
        "pauses": json.dumps(pauses, separators=(",", ":")),
        "source": "esp", "updated": int(time.time()),
    }
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM jobs WHERE key = ?", (key,)).fetchone()
        if row is None:
            # Same print under a new key: the ESP32 restarted mid-print and recomputed the start
            # as now - job.duration (which leaves out pauses, so it can move by hours). One job
            # per printer at a time: its running row, or a row with nearly the same start.
            row = conn.execute(
                "SELECT * FROM jobs WHERE source = 'esp' AND printer = ? AND job_name = ? "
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
            "SELECT id, notes FROM jobs WHERE source = 'esp' AND printer = ? AND result IS NULL "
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
            # Missing values never erase stored ones (a record without pauses after a reboot)
            if not pauses:
                fields["pauses"] = None
            cols = [c for c in cols if fields[c] is not None or c in ("result", "part_number")]
            job_id = row["id"]
            conn.execute(f"UPDATE jobs SET {', '.join(c + ' = ?' for c in cols)} WHERE id = ?",
                         [fields[c] for c in cols] + [job_id])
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
    rows = conn.execute(
        "SELECT * FROM jobs_view ORDER BY COALESCE(start, end) DESC, id DESC").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["pauses"] = json.loads(d["pauses"]) if d["pauses"] else []
        except json.JSONDecodeError:
            d["pauses"] = []
        out.append(d)
    return out


EXPORT_COLS = ["id", "part_number", "printer", "part", "job_name", "result", "duet_result",
               "start", "end", "job_duration_s", "printing_s", "paused_s", "extruded_mm",
               "filament_mm", "percent", "mid_print", "source", "notes"]


def fmt_time(t) -> str:
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M") if t is not None else ""


def write_csv(jobs: list[dict], f) -> None:
    """Export: unix times as local "YYYY-MM-DD HH:MM", durations in hours (Excel-friendly)."""
    w = csv.writer(f)
    w.writerow(EXPORT_COLS[:7] + ["start", "end", "job_duration_h", "printing_h", "paused_h",
                                  "filament_m", "gcode_filament_m", "percent", "mid_print",
                                  "source", "notes"])
    h = lambda s: "" if s is None else f"{s / 3600:.2f}"  # noqa: E731
    m = lambda mm: "" if mm is None else f"{mm / 1000:.2f}"  # noqa: E731
    for j in jobs:
        w.writerow([j[c] if j[c] is not None else "" for c in EXPORT_COLS[:7]] + [
            fmt_time(j["start"]), fmt_time(j["end"]), h(j["job_duration_s"]), h(j["printing_s"]),
            h(j["paused_s"]), m(j["extruded_mm"]), m(j["filament_mm"]),
            "" if j["percent"] is None else f"{j['percent']:.1f}", j["mid_print"], j["source"],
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
    except sqlite3.IntegrityError:
        raise SystemExit(f"part number {number} is already used")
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
          f"{'printing':>12} {'paused':>12} {'fil. m':>8} {'%':>6} {'result':9} src")
    for j in jobs:
        pct = "-" if j["percent"] is None else f"{j['percent']:.1f}"
        fil = "-" if j["extruded_mm"] is None else f"{j['extruded_mm'] / 1000:.0f}"
        pn = "-" if j["part_number"] is None else j["part_number"]
        print(f"{j['id']:>4} {pn:>4} {j['printer']:2} {j['part'] or '?':4} "
              f"{fmt_time(j['start']) or '-':16} {fmt_time(j['end']) or '-':16} "
              f"{dur(j['job_duration_s']):>12} {dur(j['printing_s']):>12} {dur(j['paused_s']):>12} "
              f"{fil:>8} {pct:>6} {j['result'] or 'running':9} {j['source']}"
              + ("  *mid-print" if j["mid_print"] else ""))


# ============================ Historic import: Print LOg.xlsx ============================
XNS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
XLSX_COLS = {"A": "printer", "B": "number", "C": "part", "D": "start", "E": "end",
             "G": "filament", "K": "duration", "N": "notes"}
XLSX_FIRST_ROW = 4  # rows 1-3: title and headers
# Corrections confirmed by the user, by Excel row (applied after the old-log match)
XLSX_FIXES = {
    65: {"fields": {"paused_s": 0, "pauses": "[]", "extruded_mm": None, "mid_print": 0},
         "note": "finished without pauses or problems (user); the log's filament (2 m) was partial"},
}
# Changes to the raw Excel row before it is checked (user's corrections, 2026-12-10)
XLSX_ROW_EDITS = {
    5: {"row": {}, "completed": True, "note": "no start date, completed (user)"},
    7: {"row": {}, "completed": True, "note": "no start date, completed (user)"},
    8: {"row": {}, "completed": True, "note": "no start date, completed (user)"},
    9: {"row": {}, "completed": True, "note": "no start date, completed (user)"},
    56: {"row": {}, "completed": True, "note": "no dates, completed (user)"},
    57: {"row": {"part": "BB"}, "note": "part B2 in the Excel = BB (user)"},
    58: {"row": {"part": "BB"}, "note": "part B2 in the Excel = BB (user)"},
}


def read_xlsx(path: Path) -> list[dict]:
    """Sheet1 rows as {"row", printer, number, ...} (raw strings), with zipfile + xml only."""
    with zipfile.ZipFile(path) as z:
        strings = []
        if "xl/sharedStrings.xml" in z.namelist():
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", XNS):
                strings.append("".join(t.text or "" for t in si.iter(f"{{{XNS['m']}}}t")))
        sheet = ET.fromstring(z.read("xl/worksheets/sheet1.xml"))
    rows = []
    for r in sheet.iter(f"{{{XNS['m']}}}row"):
        n = int(r.get("r"))
        if n < XLSX_FIRST_ROW:
            continue
        rec = {"row": n}
        for c in r.findall("m:c", XNS):
            col = re.match(r"[A-Z]+", c.get("r")).group()
            if col not in XLSX_COLS:
                continue
            v = c.find("m:v", XNS)
            val = v.text if v is not None else None
            if c.get("t") == "s" and val is not None:
                val = strings[int(val)]
            elif c.get("t") == "inlineStr":
                val = "".join(t.text or "" for t in c.iter(f"{{{XNS['m']}}}t"))
            if val is not None and str(val).strip():
                rec[XLSX_COLS[col]] = str(val).strip()
        rows.append(rec)
    return rows


DATE_RE = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{2,4})")
TIME_RE = re.compile(r"(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([ap]\.?m\.?)?", re.IGNORECASE)
EXCEL_EPOCH = datetime(1899, 12, 30)


def parse_xlsx_time(text: str | None) -> tuple[int | None, bool]:
    """(unix, exact). Accepts "04/26/2026 9:40pm", "7/12/26, 8:34 PM", "7/3/2026  6:40:00am",
    Excel serials (46206.079...) and "(aprox)"; with "X:XX" or no time -> the day at 00:00,
    exact = False. Unparseable -> (None, False)."""
    if not text:
        return None, False
    try:
        serial = float(text)
        return int((EXCEL_EPOCH + timedelta(days=serial)).timestamp()), True
    except ValueError:
        pass
    d = DATE_RE.search(text)
    if not d:
        return None, False
    month, day, year = int(d.group(1)), int(d.group(2)), int(d.group(3))
    if year < 100:
        year += 2000
    if not 2000 <= year <= 2100:
        return None, False
    rest = text[d.end():]
    t = TIME_RE.search(rest)
    exact = bool(t) and "x" not in rest.lower().split("(")[0]
    hour = minute = second = 0
    if exact:
        hour, minute, second = int(t.group(1)), int(t.group(2)), int(t.group(3) or 0)
        ampm = (t.group(4) or "").lower()
        if ampm.startswith("p") and hour < 12:
            hour += 12
        elif ampm.startswith("a") and hour == 12:
            hour = 0
        exact = "aprox" not in text.lower()
    try:
        return int(datetime(year, month, day, hour, minute, second).timestamp()), exact
    except ValueError:
        return None, False


def parse_duration(text: str | None) -> int | None:
    """"3d 19h 48m 54s", "3d 14h55m 47s", "141h 8m (5d 21h 8m)" -> seconds."""
    if not text:
        return None
    text = text.split("(")[0]
    total, found = 0, False
    for n, unit in re.findall(r"(\d+)\s*([dhms])", text):
        total += int(n) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[unit]
        found = True
    return total if found else None


# ---------- logs/old logs ----------
LOG_TIME = r"(\d{2}/\d{2}/\d{4} \d{1,2}:\d{2} [ap]m)"


def log_time(text: str) -> int:
    return int(datetime.strptime(text, "%m/%d/%Y %I:%M %p").timestamp())


def log_duration(text: str) -> int:
    return parse_duration(text) or 0


def parse_job_log(path: Path) -> dict | None:
    """One .log file (any firmware version) -> {printer, job, start, end, duet_result,
    paused_s, extruded_mm, pauses, mid_print}. Repeated Job:/START blocks (ESP32 reboots)
    keep the first start."""
    info = {"file": path.name, "pauses": [], "mid_print": 0}
    m = re.match(r"(p[12])_", path.name)
    if m:
        info["printer"] = m.group(1)
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("Job:") and "job" not in info:
            info["job"] = job_stem(line[4:].strip())
        elif line.startswith("Printer:"):
            p = re.search(r"Printer (\d)", line)
            if p:
                info["printer"] = f"p{p.group(1)}"
        elif line.startswith("START") and "start" not in info:
            t = re.search(LOG_TIME, line)
            if t:
                info["start"] = log_time(t.group(1))
                info["mid_print"] = 1 if "mid-print" in line else 0
        elif line.startswith("PAUSE"):
            t = re.search(LOG_TIME, line)
            z = re.search(r"Z ([\d.]+) mm", line)
            pct = re.search(r"([\d.]+)%", line)
            if t:
                info["pauses"].append({"t": log_time(t.group(1)),
                                       "z": float(z.group(1)) if z else None,
                                       "pct": float(pct.group(1)) if pct else None,
                                       "secs": None, "reason": ""})
        elif line.startswith("RESUME"):
            d = re.search(r"\(paused ([^)]*)\)", line)
            if d and info["pauses"] and info["pauses"][-1]["secs"] is None:
                info["pauses"][-1]["secs"] = log_duration(d.group(1))
        elif line.startswith("FILAMENT"):
            mt = re.search(r"FILAMENT CONSUMED ([\d.]+) m\b", line)
            mm = re.search(r"FILAMENT ([\d.]+) mm\b", line)
            if mt:
                info["extruded_mm"] = float(mt.group(1)) * 1000
            elif mm:
                info["extruded_mm"] = float(mm.group(1))
        elif line.startswith("END"):
            t = re.search(LOG_TIME, line)
            r = re.search(r"\s(finished|cancelled|aborted)\b", line)
            p = re.search(r"paused ([^|]+)$", line)
            if t:
                info["end"] = log_time(t.group(1))
            if r:
                info["duet_result"] = r.group(1)
            if p:
                info["paused_s"] = log_duration(p.group(1))
    if "printer" not in info or "start" not in info:
        return None
    return info


def find_log(logs: list[dict], printer: str, start: int | None, end: int | None) -> dict | None:
    """Old log of the same printer whose start (else end) is within an hour."""
    field, t = ("start", start) if start is not None else ("end", end)
    if t is None:
        return None
    best, best_d = None, 3601
    for lg in logs:
        if lg["printer"] == printer and lg.get(field) is not None and abs(lg[field] - t) < best_d:
            best, best_d = lg, abs(lg[field] - t)
    return best


def import_xlsx(path: Path = XLSX_FILE) -> None:
    rows = read_xlsx(path)
    logs = [lg for p in sorted(OLD_LOG_DIR.rglob("*.log")) if (lg := parse_job_log(p))]
    imported, excluded, unmatched, used_logs = [], [], [], set()

    candidates = []
    for r in rows:
        if not any(k in r for k in ("printer", "number", "part")):
            continue  # empty row
        r.update(XLSX_ROW_EDITS.get(r["row"], {}).get("row", {}))
        label = f"row {r['row']} ({r.get('printer', '?')}/{r.get('number', '-')}/{r.get('part', '-')})"
        number, part = r.get("number", ""), r.get("part", "")
        start, start_exact = parse_xlsx_time(r.get("start"))
        end, end_exact = parse_xlsx_time(r.get("end"))
        notes = r.get("notes", "")
        reason = None
        if r.get("printer") not in ("1", "2"):
            reason = "no printer"
        elif not number.isdigit():
            reason = f"no part number ({number or 'empty'})"
        elif part not in PART_LIST:
            reason = f"part code {part!r} not in the list"
        elif (r.get("duration") or "").upper() == "PRINT ERROR":
            reason = "PRINT ERROR"
        elif "cancel" in notes.lower():
            reason = "cancelled (notes)"
        elif r.get("start") and not r.get("end"):
            reason = "started, never finished (failed attempt)"
        elif r.get("end") and end is None:
            reason = f"unreadable end {r.get('end')!r}"
        if reason:
            excluded.append(f"{label}: {reason}")
            continue
        candidates.append((r, label, int(number), part, start, start_exact, end, end_exact, notes))

    # A part number used twice: keep the row with an end date
    by_number = {}
    for c in candidates:
        by_number.setdefault(c[2], []).append(c)
    keep = []
    for number, cs in by_number.items():
        if len(cs) > 1:
            with_end = [c for c in cs if c[6] is not None]
            winner = with_end[-1] if with_end else cs[-1]
            for c in cs:
                if c is not winner:
                    excluded.append(f"{c[1]}: number {number} also on row {winner[0]['row']}")
            cs = [winner]
        keep += cs

    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        for r, label, number, part, start, start_exact, end, end_exact, notes in keep:
            printer = f"p{r['printer']}"
            note = [notes] if notes else []
            if r.get("start") and not start_exact:
                note.append(f"start time inexact in the Excel: {r['start']}")
            if r.get("end") and not end_exact:
                note.append(f"end time inexact in the Excel: {r['end']}")
            lg = find_log([x for x in logs if x["file"] not in used_logs], printer, start, end)
            duration = parse_duration(r.get("duration"))
            filament = r.get("filament")
            fields = {
                "key": f"xlsx|{printer}|row{r['row']}", "printer": printer,
                "job_name": None, "part": part, "part_number": number,
                "result": "completed", "duet_result": None,
                "start": start, "end": end, "duration_s": duration, "paused_s": None,
                "extruded_mm": float(filament) if filament and filament.replace(".", "").isdigit() else None,
                "filament_mm": None, "percent": None, "mid_print": 0, "pauses": "[]",
                "source": "xlsx", "updated": int(time.time()),
            }
            if lg:
                used_logs.add(lg["file"])
                fields["job_name"] = lg.get("job")
                fields["duet_result"] = lg.get("duet_result")
                fields["paused_s"] = lg.get("paused_s")
                fields["mid_print"] = lg["mid_print"]
                fields["pauses"] = json.dumps(lg["pauses"], separators=(",", ":"))
                if lg.get("extruded_mm") is not None:
                    fields["extruded_mm"] = lg["extruded_mm"]
                if lg.get("end") is not None:
                    fields["end"] = lg["end"]  # exact, the Excel end was typed by hand
                if lg["mid_print"] == 0 or start is None or not start_exact:
                    fields["start"] = lg["start"]
                note.append(f"log: {lg['file']}")
            else:
                unmatched.append(label)
            edit = XLSX_ROW_EDITS.get(r["row"])
            if edit:
                note.append(edit["note"])
            if r.get("start") is None and not (edit and edit.get("completed")):
                # no start date: counted as cancelled (user's decision)
                fields["part_number"], fields["result"] = 0, "cancelled"
                note.append(f"Excel number {number}, no start date: counted as cancelled")
            fix = XLSX_FIXES.get(r["row"])
            if fix:
                fields.update(fix["fields"])
                note.append(fix["note"])
            fields["notes"] = "\n".join(note) or None
            cols = list(fields)
            conn.execute(
                f"INSERT INTO jobs ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
                f"ON CONFLICT(key) DO UPDATE SET "
                + ", ".join(f"{c} = excluded.{c}" for c in cols if c != "key"),
                [fields[c] for c in cols])
            imported.append(f"{label}" + (f"  <- {lg['file']}" if lg else ""))
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    print(f"Imported {len(imported)} completed prints from {path.name}:")
    for s in imported:
        print("  " + s)
    print(f"\nExcluded {len(excluded)} rows:")
    for s in excluded:
        print("  " + s)
    print(f"\nNot found in {OLD_LOG_DIR.name}/ ({len(unmatched)}): " + ", ".join(
        s.split(" (")[0] for s in unmatched))
    rest = [lg["file"] for lg in logs if lg["file"] not in used_logs]
    if rest:
        print(f"\nOld logs not matched to a row ({len(rest)}):")
        for f in rest:
            print("  " + f)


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
    elif cmd == "import-xlsx":
        import_xlsx(Path(argv[1]) if len(argv) > 1 else XLSX_FILE)
    else:
        print(__doc__)
        sys.exit(2)


if __name__ == "__main__":
    main(sys.argv[1:])
