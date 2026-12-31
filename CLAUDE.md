# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repo is

Monitoring and configuration for two BlackBelt 3D printers (Duet 3 MB 6HC mainboard + 3HC
expansion board, RepRapFirmware) at `192.168.1.243` (printer 1) and `192.168.1.188`
(printer 2). All monitoring runs on the ESP32s (one per printer);
the PC only stores logs (and, from the twin, sends the printer alerts while an ESP32 is offline). Parts:

1. **`load cel/hx711/`** — PlatformIO firmware, one build per printer (`pio run -e p1` / `-e p2`):
   printer monitor (port of `alarm.py`: Duet polling, ntfy alerts, job logs), load cells (two
   HX711), spool monitor (port of `spool_monitor.py`: live rate, time left, low-filament alert)
   and the web dashboard.
2. **`log_server.py`** — PC log receiver (stdlib only, port 5052): the ESP32s POST job-log lines,
   printer replies and load-cell rows; written to `logs/` in the old formats. Also `POST /record`
   → **`jobs_db.py`** (SQLite `logs/jobs.db`, see below).
3. **`twin/`** — read-only digital twin web app on the PC (stdlib only, port 5053), see below.
4. **`backup_monitor.py`** — `Monitor(key)`: port of `printer.cpp`'s ntfy alerts for one
   printer (no Filament Low, no job logs), `start()`/`stop()` threads, `snapshot()` (its last
   Duet reads, shown by the twin while it runs); run by the twin's watchdog or by hand (`python backup_monitor.py p1|p2`). Keep its alert texts/conditions and
   constants in sync with `printer.cpp` / `config.h`.
5. **`temporal_servo_test/`** — temporary test bench for a Feetech STS3215 12 V bus servo
   (planned use: move the Hall magnet to drive retraction/feed). Own PlatformIO project
   (`pio run -t upload -t monitor` from that folder, ESP32-S3 like P1, own gitignored
   `include/secrets.h` with WiFi only). `src/esp32_temp.cpp`: Waveshare Bus Servo Adapter (A)
   (jumper A, servo RX/TX on GPIO 12/13, optional Hall on ADC1 `HALL_PIN`), own STS protocol
   implementation (no library), serial console (`help`); over WiFi (`bb-servo.local`)
   `/api/state` (cached, polled every 100 ms), `/api/info` (EEPROM), `/api/cmd?c=<console cmd>`
   (returns the command's output). `servo_web.py` (stdlib, port 5054) serves `web/index.html`
   on localhost and proxies `/api/*` to the ESP32.
6. **`config.g/` and `macros/`** — RepRapFirmware config and G-code macro files that live on
   each printer's SD card, kept here for reference/version control. `GCODE_CHEATSHEET.md`
   documents the G/M-codes used in them.
7. **Reference only, not run:** `alarm.py`, `load cel/spool_monitor.py` (+ `.html`,
   `spools.json`), `run_alarm.bat` — the previous PC version; `legacy_alarm.py` — an older,
   larger `alarm.py` (stall detection, MCU temp, VIN, heater/filament-sensor faults). When
   porting a check from them, follow the firmware's conventions (`prev*` edge detection,
   `notifyOnce`).

See `README.md` for the user-facing overview and setup steps.

## Building / running

```bash
cd "load cel/hx711"
pio run -e p1 -t upload -t monitor   # -e p2 for P2 (both ESP32-S3-WROOM-1)
python log_server.py                 # on the PC (or run_log_server.bat)
```

`pio` may not be on PATH: it is at `~/.platformio/penv/Scripts/pio.exe`. Both envs must compile. There is no test suite or linter.

**`load cel/hx711/include/secrets.h`** (gitignored; template `secrets.example.h`) defines
`WIFI_SSID`, `WIFI_PASS`, `NTFY1`, `NTFY2`, optional `LOG_SERVER_URL` (`http://<pc-ip>:5052`,
empty/undefined = no PC logs), optional `PEER_URL` and optional `OTA_PASS` (firmware update
over WiFi: `pio run -e p1_ota|p2_ota -t upload` runs `ota_upload.py`, which POSTs the .bin to
`/update` with Basic auth `ota:OTA_PASS`; allowed while printing). Never commit or echo its contents.
`calibration.py` uses `pyserial` (in `requirements.txt`).

## Firmware architecture (`load cel/hx711/src/`)

`config.h` holds everything per printer, chosen by `-D PRINTER_NUM` (pins, `PRINTER_URL`,
`NTFY_URL`, `PRINTER_KEY` p1/p2, `PRINTER_SHORT` `P1 (243)`/`P2 (188)` (printer name in ntfy messages), `PEER_URL`, cell defaults from the old `spools.json`) and the
constants ported from the Python (`RATE_WINDOW`, `JUMP_THRESHOLD`, `TENSION_OFFSET`,
`FILAMENT_LOW_HOURS`, ...). Keep both printers' blocks in sync when adding a setting.

Tasks: `loop()` (core 1) runs the web server and HX711 reads; on core 0, `reply`
(every `REQUEST_REPLY_MS` = 0.5 s), `state` (every 10 s), `net` (sends ntfy + PC logs) and
`wifi` (`wifi_guard.cpp`) tasks.
HTTP calls that may be slow (ntfy over TLS, the PC) only happen in `net`, through queues, so a
slow/offline PC or ntfy never delays polling or the web page.

- **`printer.cpp`** (port of `alarm.py`, for this ESP32's printer only): `checkReply`
  (`seqs.reply` change → `/rr_reply` → logged on the PC only, no ntfy: pause/resume come from
  `checkStateStatus`, print start/end from `checkJobLog`; the replies from the last `REQUEST_STATE_MS` + 5 s
  are added to the "Print Paused" ntfy and the job-log `PAUSE` line as the reason), and every
  10 s `readJob` (one filtered `job` read: layer, job log, twin) → `checkStateStatus` →
  `checkDuetReachable` → `readBeltZ` (every poll) → `checkJobLog` → `publishJob` →
  `checkPartEdge` → `checkFilamentTime` (`jobZValid()` = belt Z read this poll and `job.layer`
  ≥ 1). All Duet reads go through
  `duetModel()` = `GET {PRINTER_URL}/rr_model?key=...` (ArduinoJson, with a filter for `job`).
  See the [Object Model docs](https://github.com/Duet3D/RepRapFirmware/wiki/Object-Model-Documentation)
  and `isPrinting`/`isStopped` for the state vocabulary.
  - **Edge detection**: each check compares the polled value with its `prev*` variable and only
    notifies on a *transition*. Update `prev*` even when not notifying.
  - **`notifyOnce(problem, ...)` / `clearProblem()`**: for conditions that recur every poll.
    Bounded list (`MAX_NOTIFIED`), oldest key evicted first.
  - **Job logs**: a job = `job.file.fileName` non-null; start = now − `job.duration` −
    `job.pauseDuration` (`duration` leaves pauses out); ends when
    `fileName` goes null or changes. Lines (START, PAUSE, RESUME, FILAMENT CONSUMED, END) go to
    `pclogJobLine(key, base, line)`; the PC picks the file name (`<base>.log`, `_2`, `_3`...)
    and maps `key` (base + start unix) to it. Extruded length = sum of positive
    `job.rawExtrusion` deltas. Result (`jobResult`): RRF 3.5 has no `lastFileCancelled` /
    `lastFileAborted`, so finished = the last poll's `job.filePosition` within `FILE_END_MARGIN`
    of `job.file.size`, else cancelled (aborted counts as cancelled); unknown position → filament
    share. The twin's report draws the whole piece only if finished and ≥ 99 %. A new job also sends the "Print Started" ntfy, skipped on the
    first job read after boot (`jobPolled`) so a print already running isn't announced.
  - **Job records** (`jobRecord` → `pclogRecord` → `POST /record`, same ordered queue): the
    `jobLogJson` object (= `printer.job_log`) + `job` + `printer`, sent after the job's first read
    (`recordSent`, end null = running), at each pause / resume and in `jobLogEnd` for every result.
  - **Job log in NVS** (`jobLogSave` / `jobLogRestore`, namespace `joblog`): saved at start, first
    record, each pause / resume and the edge alert; erased at the end (or at boot without a job).
    On the first job read after boot, a saved log of the same Duet job (file + size +
    lastModified, `job.duration` not lower than saved, start within 30 min of now − duration −
    pauseDuration) is restored: same key/start, pauses, filament (next `rawExtrusion` delta covers
    the gap), edge state; `RESTART` job-log line, no "Print Started". Survives reboots, OTA and USB
    flashing (not `pio run -t erase`).
  - **Pauses / last job**: each pause is stored in `jobLog.pauses` (time, belt Z if `jobZValid`,
    % = `rawExtrusion` / `job.file.filament`, duration, reason; max `MAX_PAUSES`) and written to
    the `PAUSE` line as `Z <mm> mm  <pct>%`. `publishJob` copies `jobLog` to `sharedJob` (under
    `stateLock`) every poll; `printerStatusJson` sends it as `printer.job_log` in `/api/spools`
    (`file`, `size`, `last_modified`, `key`, `base`, `start`, `end`, `result`, `extruded_mm`,
    `percent`, `paused_s`, `z` = last belt Z of the job, `pauses`), kept after the end until the
    next job starts (the twin's finished view and report). `printer.job` is the raw Duet `job`.
  - `checkPartEdge`: while printing and `jobZValid()` (during the start G-code Z still
    holds the previous print's position until its `G92 Z0`), uses belt Z (≈ 0 at the
    start by `G92 Z0`) and, once per job, notifies "Part Reaching Edge" (+ `EDGE` job-log line)
    when it reaches `PRINTER_FRONT_MM` − `PART_EDGE_WARN_MM`; skipped if a job running at boot
    is already past it.
  - `checkDuetReachable`: `state.status` failing ≥ `DUET_DOWN_POLLS` polls in a row spanning
    `DUET_DOWN_MS` → "Duet Unreachable" (`notifyOnce("duet_unreachable")`, urgent) only if the
    last known state was printing/pausing/paused/resuming or a job was loaded (`prevFile`); idle
    without a job = serial log only. "Duet Back Online" (+ `clearProblem`) only after that alert.
    Same logic in `backup_monitor.check_reachable`.
  - `checkFilamentTime` reads the spool module directly: only cells with `consuming`, using
    `hours_left_live`, skipping cells at/below `empty` (+ tension offset); key
    `filament_low:cellN`, re-armed above `FILAMENT_CLEAR_HOURS`.
  - Shared state for the dashboard and the twin is in `shared` under `stateLock`
    (`printerStatusJson` → `/api/spools` `printer`: `status`, `online`, `layer`, `file`,
    `last_seen` (last `state.status` answer), `now` (ESP32 clock), `z`, `job` = the filtered
    Duet `job` as read). The twin reads the Duet only through it: keep these fields.
- **`spool.cpp`** (port of `spool_monitor.py` `CellHistory` + `cell_view`): per-cell ring buffer
  of (unix, counts) over `RATE_WINDOW`, jump detection (median of last 15), least-squares live
  rate, current = fitted value or last-minute mean (`FIT_MAX_DEVIATION`), `TENSION_OFFSET` added
  while consuming. Per-cell config (`full`/`empty`/`ref_rate`/`note`) + peer URL are stored in
  NVS (`Preferences`, edited at `/config`), defaults in `config.h`. Samples are only added once
  `spoolReady()` (clock set by NTP and the PC history reload attempted).
- **`cells.cpp`**: HX711 reads every 2 s (non-blocking `millis()` timer), serial
  `HX711 #<n> reading: <raw>` (parsed by `calibration.py` — update its regex if this changes),
  on-board calibration (`/calib`, Welford mean/std over `CALIB_WINDOW` = 100,
  `[calib] ...` serial lines). When done, `spoolCalibrate()` replaces the cell's `empty` or
  `full` (closest within `CALIB_MATCH_TOLERANCE`, skipped if std > `CALIB_MAX_STD` or the cell
  is consuming) and saves the config to NVS like `/config`. Feeds `spoolAdd` and `pclogCells`.
- **`ntfy.cpp`**: `notify()` queues (adds the timestamp like `alarm.py`), `ntfyProcess()` sends
  over HTTPS (`setInsecure()`); failures are logged, never retried or raised.
- **`pclog.cpp`**: queues for the PC (`/job`, `/reply` events in order; `/cells` rows once a
  minute, max `PCLOG_MAX_ROWS` kept while the PC is down). `pclogLoadHistory()` at boot streams
  `GET /cells/recent` into the spool history. `pclogSavePending()` (called by the WiFi guard
  before its restart) writes the pending `/job`, `/history` and the last `/record` per key to NVS
  (namespace `pclog`, ≤ `PCLOG_NVS_MAX` bytes, oldest dropped); `pclogBegin()` queues them again.
  `/reply` events and `/cells` rows are not kept.
- **`wifi_guard.cpp`**: the only code that connects the WiFi (`setAutoReconnect(false)`,
  `persistent(false)`, `setSleep(false)`; the core still retries once by itself on the first
  disconnect after boot). Constants `WIFI_*` in `config.h`. Own task: attempt now, then every
  `WIFI_RETRY_MS` (never over one in progress, done = IP, a disconnect event or
  `WIFI_CONNECT_TIMEOUT_MS`); radio off/on after `WIFI_RADIO_CYCLE_FAILS`. "Connected without a
  network" = no TCP connect (refused counts as reachable, lwIP sockets) to the gateway:80 or the
  printer for `WIFI_NO_NET_MS` → disconnect + reconnect. An outage ends only when that probe
  works. `ESP.restart()` after `WIFI_RESTART_MS` (`WIFI_RESTART_BACKOFF_MS` while `restarts` in
  NVS > 0, reset after `WIFI_STABLE_MS` up), held while `calibRunning()` / `otaBusy()`. After a
  reconnection: `MDNS.end/begin`, HTTP self-check `GET /data`, `webRestart()` from `loop()`
  (`wifiGuardTakeWebRestart`) if it fails. `onEvent` callback only updates counters under a
  `portMUX`; the rest is under `lock`. Diagnostics: ring of `WIFI_DIAG_MAX` `Outage` structs as
  one blob in NVS namespace `wifidiag` (bump `DIAG_VERSION` if the struct changes), written at
  an outage's start, end and before a restart, never per attempt; an outage still open at boot
  becomes `reset`. A boot outage is stored only once it lasts `WIFI_RETRY_MS` (the core's own first-connect retry fails the first attempt at almost every boot). `GET /api/wifi`
  = `wifiGuardJson()`. While the WiFi is down the other tasks skip their work
  (`WiFi.isConnected()`).
- **`web.cpp` + `pages.h`**: `/` dashboard (fetches its own `/api/spools` and the peer's, CORS
  open), `/config`, `/calib`, `/api/spools` (same shape as the old `spool_monitor.py` API with
  only this printer, plus `printer`, `self`, `peer`), `/api/config` GET/POST, `/data`,
  `/calibration`, `/calibration/start|cancel`, `/update` (page + POST firmware, `Update` lib,
  restart 1.5 s after success), `/api/wifi` (WiFi guard). `/api/spools` also has `fw` (= build
  date/time `FW_BUILD`).

Pins (both S3): cell 1 DOUT 17 / SCK 18, cell 2 DOUT 15 / SCK 16 — avoid GPIO 19/20
(native USB). The ESP32s get their IP by DHCP; `PEER_URL` (or
`/config`) and `calibration.py` (`P1_IP` = `192.168.1.132`, `P2_IP` = `192.168.1.187`) must
match. mDNS names: `bb-p1.local`, `bb-p2.local`. Cells are named `p1_cell1`/`p1_cell2`,
`p2_cell1`/`p2_cell2`. `hx711/.pio/` is build output — don't edit.

## `log_server.py`

`ThreadingHTTPServer` on `LOG_SERVER_PORT` (5052). Writes `logs/<base>.log` (index in
`logs/.job_index.json`), `logs/replies_<slug>.jsonl`, `logs/load_cells/<printer>_<date>.csv`
(header `time,unix,cell1,cell2`, rows not newer than the last written are skipped) and
`logs/print_time_history.csv` (one row per completed print from `POST /history`, sent by
`jobLogEnd` only if `finished` and `rawExtrusion` ≥ 95% of `job.file.filament`, so prints
resumed mid-file are left out; `part_name()` = capitalized words after the `35_09_3DXTECH_V_`
prefix, before ` - `/a number/a lowercase word, joined by `_`; duplicates skipped by `key`). Names are validated with `SAFE_NAME`. `logs/` is gitignored.
`POST /record` → `jobs_db.insert_record` under `lock` (sqlite errors → 500 so the ESP32 retries).

## `jobs_db.py` (jobs database)

Only module that knows the schema (`SCHEMA`, `PRAGMA user_version` = `SCHEMA_VERSION`: bump it
and add a `MIGRATE_V<n>` run by `_migrate` in one transaction). `logs/jobs.db` (`JOBS_DB` env =
another file, for tests), WAL, `foreign_keys=ON`. Schema v2: `jobs` (one row per job, raw values:
unix s, s, mm; `CHECK`s on printer/result/duet_result), `pauses` (`job_id` + `t` key: t, z, pct,
secs, reason), `parts` (code, name) and `part_names` (G-code names → part code); view
`jobs_view` adds `part_name`, `job_duration_s` (`duration_s` if set, else end − start) and
`printing_s` (− `paused_s`). `read_jobs` gives each job its `pauses` list (same shape as the
ESP32's).
`insert_record`: upsert by `key`, or the same printer + job name with a running row or a start
within `MATCH_START_S` (ESP32 reboot: new key, start shifted by the pauses `job.duration` leaves
out; the earliest start is kept); missing values never erase stored ones; a running record for a
closed row is ignored; other running rows of that printer → `review` ("end record not received");
pauses are merged by `t` (a record after an ESP32 reboot only has the new ones).
`result`/`part_number` are decided once, on the first final record: `classify` = completed
(Duet `finished` and `percent` ≥ `COMPLETE_PCT` 99.0 → `max(FIRST_NEW_PART 37, max + 1)`),
cancelled (0), review (percent unknown, NULL); `duet_result` keeps the Duet's word. `part_code`:
`part_names`, longest first (`Roof_Slant_Mirror_Mirror` = old name of RS), NULL if none matches;
a new part = `add-part`, no code change. CLI: `list`, `set-part`, `set-note`, `export`, `parts`,
`add-part`. Rows with key `xlsx|<printer>|row<n>` were
imported once from `logs/Print LOg.xlsx` + `logs/old logs/`; the importer was removed (git history).

## `twin/` (digital twin)

`twin_server.py` (`ThreadingHTTPServer`, `TWIN_PORT` 5053) doesn't poll the Duets: one thread
per ESP32 polls `/api/spools` every `ESP_POLL_S` (10 s) and takes the spools and the Duet state
from its `printer` block (`duet_view`; data up to ~20 s old; `online` = false when
`now − last_seen` > `STALE_S` (30 s), the page then shows "no data from the Duet since hh:mm";
an old firmware without `job`/`z` still gives status/file/layer). `GET /api/state` returns it. When `job.file.fileName`
changes, the G-code is streamed from `rr_download` through `gcode.Parser` (outer walls only,
points < 1.5 mm apart dropped) and cached gzipped in `twin/cache/<hash>.json.gz`
(`/api/piece/<p1|p2>`). STLs in `twin/models/` are matched by `job.build.objects` name or G-code
name. `web/app.js` (Three.js 0.160 from jsDelivr, no build) draws in the part frame:
h = y·sin(A), d = z − y·cos(A), A = `;Gantry Angle` from the G-code header (35 on these
printers; verified with a real file). Views per printer: **3D** (default) / **Top** = a rough
printer model (`PRINTER` sizes, mm) with only the printed part, moved along the belt from the
nozzle line (part → printer = 180° turn about the vertical, not a mirror), spools sized by the
load-cell % (green = feeding, red = not), the length already out of the printer, and an animated
nozzle line on the gantry plane (frozen in place unless `state.status` is processing/simulating); **Part** = the piece alone, printed + still to print. Printed = layers with G-code Z ≤ belt Z (Duet
`machinePosition`; `G92 Z0` at the start makes it match the G-code). Job % and time left are filament based (`rawExtrusion` / `job.file.filament`,
`timesLeft.filament`), like DWC. `job.history` = average `print_min` of the same part in
`logs/print_time_history.csv` (`history_for`, imports `part_name` from `log_server.py`); the page
shows "historic end" = now + average − `job.duration` (the Duet excludes pauses from it).
ESP32 watchdog (`Watchdog`, fed by `poll_esp`): `/api/spools` unanswered for
`backup.ESP_DOWN_S` (120 s, from twin start too) → one `state.status` + `job` request to the Duet
(repeated every `DUET_CHECK_S` while it doesn't answer); if it answers → "ESP32 Offline" ntfy +
`backup_monitor.Monitor` in `backups[key]`, `state[key].backup` = true (shown on the card), and
the card shows the monitor's `snapshot()` (`backup_view`); stopped with "ESP32 Back Online"
after `ESP_BACK_OK` answers in a row. The only other Duet request is the G-code download.
`TWIN_BACKUP=0` disables it.
**Pauses / finished job / reports:** `poll_esp` stores `printer.job_log` (firmware, above) as
`state[key].esp_job`; `refresh_job` sets `state[key].pauses` (only if the ESP32 job is the running
Duet job, or the ended one) and `state[key].finished` (`finished_view`: the ended ESP32 job, also
or, while the backup monitor runs, a stale running job log with `result` null) until a new job
starts; `poll_esp` passes `finished` to `update_piece` so the piece stays. The page draws `pauses` in the
Part view only (`Viewer.setPauses`: red copies of the gantry plane + `dimension()`), freezes the
piece at `finished.z` and shows a "Job finished/cancelled" tag + Report link. `check_report`
(from `poll_esp`) writes `logs/reports/<date>_<job>_<p1|p2>.html` (from `base`) once per ESP32 job `key`
(`logs/reports/.index.json`) when the piece is ready (without the image if the G-code can't be
read), via `twin/report.py` (table + SVG side view: top silhouette per belt bin, printed part
clipped at the last Z, pause lines tilted at the gantry angle; `python twin/report.py
<cache.json.gz> [dir]` writes a test report). Served at `/reports/<file>`.
**Records:** `GET /api/records` (`read_records`: `jobs_db.connect(readonly=True)` + `report` link
from `report_index` by the same key; the twin never writes the database) and `/api/records.csv`
(`jobs_db.write_csv`); `web/records.html` + `records.js` (client-side filters/sort, per-part
averages of completed jobs, reload every 60 s), linked from the headers of `index.html` and `flow.html`.
`web/flow.html` + `flow.js` (static, no API): animated data-flow diagram (who asks whom, timings
from `config.h` / `pclog.cpp` / `twin_server.py`); `NODES`/`FLOWS`/`STORIES` are hand-written —
update them when a poll period or a request between devices changes. `#story-N` opens a story.

## `load cel/calibration.py`

`python calibration.py [p1[=SOURCE]] [p2[=SOURCE]]`, SOURCE = COM port or ESP32 IP/URL (default:
both printers over WiFi). One reader thread per printer (serial, or WiFi polling `/data`,
skipping repeated `seq`) feeds a shared queue; prints mean / std-dev per printer/cell every 100
readings (also appended to `load cel/calibration_<P1|P2>_cell<N>.log`).
`python calibration.py report [DIR]` (also run on Ctrl+C) rebuilds `calibration_results.txt`
from the logs; text below its "Manual notes" marker is kept.

## `config.g/` and `macros/`

Per-printer RepRapFirmware startup config (`config.g/<ip>_config.g`) and macros
(`macros/macros_<ip>/` for jogging/homing, `macros/load/<printer-num>/` for filament
load/unload and pause/resume G-code run on the Duet board itself). These are firmware-side
files edited for the physical printers and uploaded via the Duet Web Control UI. Printer
"188"/"243" numbering in macro folder names refers to the last IP octet.
