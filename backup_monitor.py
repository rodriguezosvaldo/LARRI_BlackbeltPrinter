"""Backup printer monitor for ONE printer, while its ESP32 is offline. Standard library only.

Normally started by the twin (twin/twin_server.py): when an ESP32's /api/spools hasn't answered
for ESP_DOWN_S while its Duet does, the twin runs a Monitor for that printer in a thread and
stops it once the ESP32 answers again. It can also be run by hand:

    python backup_monitor.py p2              # or p1
    python backup_monitor.py p2 --esp32 http://192.168.1.187 --keep

It sends the same ntfy alerts as the firmware's printer monitor (printer.cpp), to that printer's
topic: Print Started / Paused (with the Duet's reason) / Resuming / Stopped / Halted / Finished /
Cancelled / Aborted, Part Reaching Edge and Duet Unreachable / Back Online, marked "(PC backup
monitor)". Not covered: Filament
Low (the load cells are on the ESP32) and job logs (log_server.py only gets them from the ESP32).
Run by hand, it exits by itself once the ESP32 answers ESP_BACK_OK times in a row (--keep: never).

ntfy topics: NTFY1 / NTFY2 from the environment, else .env, else load cel/hx711/include/secrets.h.
"""
import argparse
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent

PRINTERS = {
    # key: Duet, ESP32 (DHCP, same as calibration.py / twin_server.py), ntfy variable, label
    "p1": {"duet": "http://192.168.1.243", "esp": "http://192.168.1.132", "ntfy": "NTFY1",
           "short": "P1 (243)"},
    "p2": {"duet": "http://192.168.1.188", "esp": "http://192.168.1.187", "ntfy": "NTFY2",
           "short": "P2 (188)"},
}

# Same values as load cel/hx711/src/config.h
REQUEST_REPLY_S = 0.5
REQUEST_STATE_S = 10
PAUSE_REPLY_WINDOW_S = REQUEST_STATE_S + 5
PRINTER_FRONT_MM = 800
PART_EDGE_WARN_MM = 10
FILE_END_MARGIN = 65536  # finished = G-code read to within this of its end (printer.cpp jobResult)
DUET_DOWN_S = 60    # "Duet Unreachable": failed polls in a row for this long (DUET_DOWN_MS)...
DUET_DOWN_POLLS = 3  # ...and at least this many
TIMEOUT = 10

# ESP32 watchdog (twin_server.py and the stand-alone run)
ESP_DOWN_S = 120  # no /api/spools answer for this long = offline (an OTA reboot takes ~10 s)
ESP_BACK_OK = 2   # answers in a row before handing the alerts back to the ESP32

PAUSED = {"pausing", "paused"}
PRINTING = {"processing", "simulating"}
STOPPED = {"paused", "pausing", "halted", "cancelling", "off", "idle"}


# ============================ Config / HTTP ============================
def read_ntfy(name: str) -> str:
    if os.environ.get(name):
        return os.environ[name]
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            k, _, v = line.partition("=")
            if k.strip() == name and v.strip():
                return v.strip().strip('"').strip("'")
    secrets = ROOT / "load cel" / "hx711" / "include" / "secrets.h"
    if secrets.exists():
        m = re.search(rf'#define\s+{name}\s+"([^"]+)"', secrets.read_text(encoding="utf-8"))
        if m:
            return m.group(1)
    raise RuntimeError(f"{name} not found (environment, .env or secrets.h)")


def get_json(url: str):
    with urllib.request.urlopen(url, timeout=TIMEOUT) as r:
        return json.load(r)


def get_text(url: str) -> str:
    with urllib.request.urlopen(url, timeout=TIMEOUT) as r:
        return r.read().decode("utf-8", "replace")


def esp32_alive(esp: str, key: str) -> bool:
    """The ESP32's /api/spools answers for this printer (same request the twin polls)."""
    try:
        return key in (get_json(f"{esp.rstrip('/')}/api/spools").get("printers") or {})
    except Exception:
        return False


def fmt_dt(dt: datetime, sep: str = " ") -> str:
    hour = dt.hour % 12 or 12
    return f"{dt:%m/%d/%Y}{sep}{hour}:{dt:%M} {'am' if dt.hour < 12 else 'pm'}"


def fmt_duration(seconds) -> str:
    s = max(0, int(seconds or 0))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}h {m:02d}m {sec:02d}s" if h else f"{m}m {sec:02d}s"


def job_name(file_name: str) -> str:
    return file_name.replace("\\", "/").rsplit("/", 1)[-1]


# ============================ Monitor ============================
class Monitor:
    """Port of printer.cpp's alerts for one printer. start() / stop() run it in two threads."""

    def __init__(self, key: str, duet: str | None = None, verbose: bool = True):
        cfg = PRINTERS[key]
        self.key = key
        self.duet = (duet or cfg["duet"]).rstrip("/")
        self.short = cfg["short"]
        self.ntfy = read_ntfy(cfg["ntfy"])
        self.verbose = verbose
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self.lock = threading.Lock()
        self.replies: list[tuple[float, str]] = []  # (time.monotonic(), text), last few
        self.duet_ok = True  # log Duet errors once per outage
        # prev* edge detection (state thread only)
        self.prev_seqs = None
        self.prev_status = None
        self.layer = None
        self.file = None  # job.file.fileName of the last job read
        self.z = None     # belt Z of the last poll
        self.job_polled = False
        self.down = {"fails": 0, "since": 0.0, "sent": False, "logged": False}
        # Last Duet values for the twin while it runs (snapshot()), under self.lock
        self.snap = {"online": False, "status": None, "job": None, "z": None, "last_seen": None}
        self.job = None  # {file, start, pause_start, paused_total, edge_*, mid_print}

    def log(self, text: str) -> None:
        print(f"[backup {self.key}] {text}")

    # ---------------- ntfy ----------------
    def notify(self, title: str, message: str, priority: str = "default", tags: str = "") -> None:
        message = f"{message}\n(PC backup monitor)\n\n{fmt_dt(datetime.now(), sep=chr(10))}"
        self.log(f"[ALARM] {title}: {message}")
        headers = {"Title": title, "Priority": priority}
        if tags:
            headers["Tags"] = tags
        req = urllib.request.Request(self.ntfy, data=message.encode("utf-8"), headers=headers)
        try:
            urllib.request.urlopen(req, timeout=TIMEOUT).close()
        except Exception as e:
            self.log(f"[notify error] {e}")

    # ---------------- Duet ----------------
    def model(self, key: str, flags: str):
        q = urllib.parse.urlencode({"key": key, "flags": flags})
        try:
            result = get_json(f"{self.duet}/rr_model?{q}").get("result")
        except Exception as e:
            if self.duet_ok:
                self.log(f"[duet error] {key}: {e}")
            self.duet_ok = False
            return None
        if not self.duet_ok:
            self.log("Duet answering again")
        self.duet_ok = True
        return result

    def check_reply(self) -> None:
        seqs = self.model("seqs.reply", "d99n")
        if seqs is None:
            return
        if self.prev_seqs is not None and seqs != self.prev_seqs:
            try:
                reply = get_text(f"{self.duet}/rr_reply").strip()
            except Exception:
                reply = ""
            if reply:
                self.log(f"[reply] {reply}")
                with self.lock:
                    self.replies = (self.replies + [(time.monotonic(), reply[:200])])[-4:]
        self.prev_seqs = seqs

    def recent_replies(self) -> str:
        now = time.monotonic()
        with self.lock:
            return "\n".join(t for ms, t in self.replies if now - ms <= PAUSE_REPLY_WINDOW_S)

    def read_job(self) -> dict | None:
        """One `job` read per poll (layer, job log, twin), before the status like the firmware."""
        job = self.model("job", "d99vno")
        if not isinstance(job, dict):
            self.layer = None
            return None
        self.layer = job.get("layer") if isinstance(job.get("layer"), int) else None
        self.file = (job.get("file") or {}).get("fileName")
        with self.lock:
            self.snap["job"] = job
        return job

    def read_z(self) -> None:
        axes = self.model("move.axes", "d99vno") or []
        self.z = next((a.get("machinePosition") for a in axes if a.get("letter") == "Z"), None)
        if self.z is not None:
            with self.lock:
                self.snap["z"] = self.z

    def check_state(self) -> str | None:
        status = self.model("state.status", "d99nfo")
        last = self.prev_status
        if status is not None and last is not None and status != last:
            if status == "halted":
                self.notify("Printer Halted", f"{self.short}\nstate {last} -> halted (emergency stop)",
                            "urgent", "rotating_light")
            elif status in PAUSED and last not in PAUSED:
                reason = self.recent_replies()
                self.notify("Print Paused",
                            f"{self.short}\nstate {last} -> {status}\nCurrent layer: {self.layer}\n"
                            + (f"Duet: {reason}" if reason else "No Duet message"),
                            "high", "pause_button")
            elif status == "resuming" or (status in PRINTING and last in PAUSED):
                self.notify("Print Resuming", f"{self.short}\nstate {last} -> {status}",
                            tags="arrow_forward")
            elif last in PRINTING and status in STOPPED and status != "idle":
                self.notify("Print Stopped", f"{self.short}\nstate {last} -> {status}",
                            "urgent", "octagonal_sign,warning")
        if status is not None:
            self.prev_status = status
        with self.lock:
            self.snap["online"] = status is not None
            if status is not None:
                self.snap.update(status=status, last_seen=time.time())
        if self.verbose:
            self.log(f"{datetime.now():%H:%M:%S} state: {status}  layer: {self.layer}")
        return status

    def check_reachable(self, ok: bool) -> None:
        """Same as printer.cpp checkDuetReachable: "Duet Unreachable" only if something was going
        on, "Duet Back Online" only after it."""
        d = self.down
        if ok:
            if d["sent"]:
                self.notify("Duet Back Online",
                            f"{self.short}\nAnswering again after {fmt_duration(time.monotonic() - d['since'])}"
                            f"\nState: {self.prev_status}"
                            + (f"\nJob: {job_name(self.file)}" if self.file else "\nNo job"),
                            "high", "white_check_mark")
            d.update(fails=0, sent=False, logged=False)
            return
        d["fails"] += 1
        if d["fails"] == 1:
            d["since"] = time.monotonic()
        down = time.monotonic() - d["since"]
        if d["sent"] or d["fails"] < DUET_DOWN_POLLS or down < DUET_DOWN_S:
            return
        last = self.prev_status
        if not (last in PRINTING | PAUSED | {"resuming"} or self.file):
            if not d["logged"]:
                self.log(f"Duet unreachable, last state {last} without a job: no alert")
            d["logged"] = True
            return
        d["sent"] = True
        self.notify("Duet Unreachable",
                    f"{self.short}\nNo answer from the Duet for {fmt_duration(down)} "
                    f"(switched off or network down)\nLast state: {last}"
                    + (f"\nJob: {job_name(self.file)}" if self.file else ""),
                    "urgent", "rotating_light,electric_plug")

    def snapshot(self) -> dict:
        with self.lock:
            return dict(self.snap)

    def check_job(self, status, job: dict | None) -> None:
        if status is None or job is None:
            return
        now = time.time()
        file_name = (job.get("file") or {}).get("fileName")
        first_poll = not self.job_polled
        self.job_polled = True
        if self.job and file_name != self.job["file"]:
            self.job_end(job, now)
        if not file_name:
            return
        log = self.job
        if log is None:
            # A job already running when the backup starts isn't announced (like the ESP32 at boot)
            # job.duration leaves the pauses out: + job.pauseDuration = the real start
            log = self.job = {"file": file_name,
                              "start": now - (job.get("duration") or 0) - (job.get("pauseDuration") or 0),
                              "pause_start": None, "paused_total": 0.0, "edge_warned": False,
                              "edge_checked": False, "mid_print": first_poll,
                              "file_pos": None, "size": 0}
            if not first_poll:
                self.notify("Print Started", f"{self.short}\nJob: {job_name(file_name)}",
                            tags="printer")
        if job.get("filePosition") is not None:
            log["file_pos"] = job["filePosition"]
        log["size"] = (job.get("file") or {}).get("size") or log["size"]
        if status in PAUSED and log["pause_start"] is None:
            log["pause_start"] = now
        elif status not in PAUSED and log["pause_start"] is not None:
            log["paused_total"] += now - log["pause_start"]
            log["pause_start"] = None

    def job_end(self, job: dict, now: float) -> None:
        log, self.job = self.job, None
        if log["pause_start"] is not None:
            log["paused_total"] += now - log["pause_start"]
        # RRF 3.5 has no job.lastFileCancelled: finished = G-code read to its end at the last poll
        if log["file_pos"] is None or not log["size"] or log["size"] - log["file_pos"] <= FILE_END_MARGIN:
            title, prio, tags = "Print Finished", "default", "white_check_mark"
        else:
            title, prio, tags = "Print Cancelled", "high", "octagonal_sign"
        total = job.get("lastDuration") or now - log["start"]
        self.notify(title, f"{self.short}\nJob: {job_name(log['file'])}\n"
                    f"Total {fmt_duration(total)} | paused {fmt_duration(log['paused_total'])}",
                    prio, tags)

    def check_part_edge(self, status) -> None:
        log = self.job
        if not log or log["edge_warned"] or status not in PRINTING:
            return
        if self.layer is None or self.layer < 1:
            return  # start G-code: Z still holds the previous print's position until G92 Z0
        z = self.z  # read this poll
        if z is None:
            return
        first_read = not log["edge_checked"]
        log["edge_checked"] = True
        if z < PRINTER_FRONT_MM - PART_EDGE_WARN_MM:
            return
        log["edge_warned"] = True
        if first_read and log["mid_print"]:
            return  # already past it when the backup started
        self.notify("Part Reaching Edge",
                    f"{self.short}\nThe part is about to leave the printer: it will need a support behind soon",
                    "high", "straight_ruler")

    def duet_status(self) -> str | None:
        return self.model("state.status", "d99nfo")

    # ---------------- threads ----------------
    def _reply_loop(self) -> None:
        while not self._stop.is_set():
            self.check_reply()
            self._stop.wait(REQUEST_REPLY_S)

    def _state_loop(self) -> None:
        while not self._stop.is_set():
            try:
                job = self.read_job()  # first: the pause alert shows this poll's layer
                status = self.check_state()
                self.check_reachable(status is not None)
                self.z = None
                if status is not None:
                    self.read_z()
                self.check_job(status, job)
                self.check_part_edge(status)
            except Exception as e:  # never let one bad poll stop the backup
                self.log(f"error: {e!r}")
            self._stop.wait(REQUEST_STATE_S)

    def start(self) -> None:
        self._threads = [threading.Thread(target=self._reply_loop, daemon=True, name=f"backup-{self.key}-reply"),
                         threading.Thread(target=self._state_loop, daemon=True, name=f"backup-{self.key}-state")]
        for t in self._threads:
            t.start()

    def stop(self) -> None:
        self._stop.set()


# ============================ Stand-alone ============================
def main() -> None:
    ap = argparse.ArgumentParser(description="Backup PC monitor for one printer (ESP32 offline).")
    ap.add_argument("printer", choices=sorted(PRINTERS))
    ap.add_argument("--esp32", help="that printer's ESP32 URL (default: its usual DHCP address)")
    ap.add_argument("--keep", action="store_true", help="don't exit when the ESP32 is back")
    a = ap.parse_args()
    esp = a.esp32 or PRINTERS[a.printer]["esp"]
    if not esp.startswith("http"):
        esp = "http://" + esp
    try:
        mon = Monitor(a.printer)
    except RuntimeError as e:
        raise SystemExit(str(e))
    print(f"Backup monitor for {mon.short}: Duet {mon.duet}, ESP32 {esp}"
          + ("" if a.keep else " (exits when the ESP32 answers again)"))
    mon.notify("Backup Monitor Started",
               f"{mon.short}\nThe PC sends this printer's alerts until its ESP32 is back", tags="computer")
    mon.start()
    ok_in_row = 0
    try:
        while True:
            time.sleep(30)
            if a.keep:
                continue
            ok_in_row = ok_in_row + 1 if esp32_alive(esp, a.printer) else 0
            if ok_in_row >= ESP_BACK_OK:
                break
    except KeyboardInterrupt:
        print("Stopped (Ctrl+C)")
        mon.stop()
        return
    mon.stop()
    mon.notify("Backup Monitor Stopped",
               f"{mon.short}\nESP32 answering again: it sends the alerts from now on",
               tags="white_check_mark")


if __name__ == "__main__":
    main()
