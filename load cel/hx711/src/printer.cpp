#include "printer.h"

#include <HTTPClient.h>
#include <Preferences.h>
#include <WiFi.h>
#include <math.h>
#include <vector>

#include "cells.h"
#include "config.h"
#include "ntfy.h"
#include "pclog.h"
#include "spool.h"
#include "util.h"

// See: https://github.com/Duet3D/RepRapFirmware/wiki/Object-Model-Documentation
namespace {

// ============================ Shared state (dashboard) ============================
SemaphoreHandle_t stateLock;
struct {
  bool online = false;
  String status;  // "" = unknown
  bool hasLayer = false;
  long layer = 0;
  String file;  // "" = no job
  uint32_t lastSeen = 0;  // unix time of the last state.status answer
  JsonDocument job;       // last filtered `job` (readJob), for the twin; null = never read
  bool hasZ = false;
  double z = 0;           // belt Z (move.axes Z machinePosition)
} shared;

// ====================== Previous state (edge detection) ======================
// seqs.reply: reply task only; the rest: state task only
bool hasPrevSeqs = false;
long prevSeqs = 0;
String prevStatus;  // "" = None
bool jobPolled = false;  // false until the first job read: no "Print Started" for a job
                         // already running at boot

bool prevHasLayer = false;
long prevLayer = 0;
String prevFile;  // job.file.fileName of the last job read ("" = no job)
bool hasBeltZ = false;
double beltZ = 0;

// Last Duet replies (written by the reply task, read by the state task on a pause to say why,
// e.g. "Printing paused at ... due to filament error"), under stateLock
const size_t RECENT_REPLIES = 4;
const uint32_t PAUSE_REPLY_WINDOW_MS = REQUEST_STATE_MS + 5000;  // replies since the last poll
struct {
  String text;
  uint32_t ms = 0;  // millis() when received, 0 = empty
} recentReplies[RECENT_REPLIES];
size_t recentNext = 0;
String pauseReason;  // state task only: replies shown with the last pause (job log)

// ============================ notify_once ============================
SemaphoreHandle_t notifiedLock;
std::vector<String> notified;
const size_t MAX_NOTIFIED = 32;

// Send a single alert per problem until clearProblem() is called
bool notifyOnce(const String& problem, const String& title, const String& message,
                const char* priority, const char* tags) {
  xSemaphoreTake(notifiedLock, portMAX_DELAY);
  for (const String& k : notified) {
    if (k == problem) {
      xSemaphoreGive(notifiedLock);
      return false;
    }
  }
  notified.push_back(problem);
  // Keep the list bounded (keys are cleared by clearProblem, this is only a safety net)
  if (notified.size() > MAX_NOTIFIED) notified.erase(notified.begin());
  xSemaphoreGive(notifiedLock);
  notify(title, message, priority, tags);
  return true;
}

void clearProblem(const String& problem) {
  xSemaphoreTake(notifiedLock, portMAX_DELAY);
  for (auto it = notified.begin(); it != notified.end(); ++it) {
    if (*it == problem) {
      notified.erase(it);
      break;
    }
  }
  xSemaphoreGive(notifiedLock);
}

// ============================ Duet HTTP ============================
bool httpGet(const String& path, String& body, bool logErrors) {
  WiFiClient client;
  HTTPClient http;
  http.setConnectTimeout(3000);
  http.setTimeout(10000);
  if (!http.begin(client, String(PRINTER_URL) + path)) return false;
  int code = http.GET();
  if (code != 200) {
    if (logErrors)
      Serial.printf("[get %s error] %s: %s\n", path.c_str(), PRINTER_SLUG,
                    code < 0 ? HTTPClient::errorToString(code).c_str() : String(code).c_str());
    http.end();
    return false;
  }
  body = http.getString();
  http.end();
  return true;
}

// GET /rr_model?key=...&flags=... -> doc["result"]
bool duetModel(const char* key, const char* flags, JsonDocument& doc, bool logErrors = true,
               const JsonDocument* filter = nullptr) {
  String body;
  if (!httpGet(String("/rr_model?key=") + key + "&flags=" + flags, body, logErrors)) return false;
  DeserializationError e = filter ? deserializeJson(doc, body, DeserializationOption::Filter(*filter))
                                  : deserializeJson(doc, body);
  if (e) {
    if (logErrors) Serial.printf("[get %s error] %s: %s\n", key, PRINTER_SLUG, e.c_str());
    return false;
  }
  return true;
}

// ============================ Checks ============================
bool isPrinting(const String& s) { return s == "processing" || s == "simulating"; }
bool isStopped(const String& s) {
  return s == "paused" || s == "pausing" || s == "halted" || s == "cancelling" || s == "off" ||
         s == "idle";
}
bool isPaused(const String& s) { return s == "pausing" || s == "paused"; }

String layerText() { return prevHasLayer ? String(prevLayer) : String("None"); }

void saveLastReply(const String& reply) {
  xSemaphoreTake(stateLock, portMAX_DELAY);
  recentReplies[recentNext].text = reply.substring(0, 200);
  recentReplies[recentNext].ms = millis() | 1;
  recentNext = (recentNext + 1) % RECENT_REPLIES;
  xSemaphoreGive(stateLock);
  if (!timeValid()) return;
  pclogReply(fmtTime(time(nullptr), "%Y-%m-%d  %H:%M:%S") + "," + reply);
}

// Replies received in the last PAUSE_REPLY_WINDOW_MS, oldest first, one per line ("" = none)
String recentReplyText() {
  String out;
  uint32_t now = millis();
  xSemaphoreTake(stateLock, portMAX_DELAY);
  for (size_t i = 0; i < RECENT_REPLIES; i++) {
    const auto& r = recentReplies[(recentNext + i) % RECENT_REPLIES];
    if (!r.ms || now - r.ms > PAUSE_REPLY_WINDOW_MS) continue;
    if (out.length()) out += "\n";
    out += r.text;
  }
  xSemaphoreGive(stateLock);
  return out;
}

// New M118 / error / warning message: seqs.reply changes, then rr_reply has the text
void checkReply() {
  static bool lastFailed = false;
  JsonDocument doc;
  if (!duetModel("seqs.reply", "d99n", doc, !lastFailed)) {
    lastFailed = true;  // log once per outage, this runs every 0.5 s
    return;
  }
  lastFailed = false;
  if (!doc["result"].is<long>()) return;
  long seqs = doc["result"].as<long>();
  if (hasPrevSeqs && seqs != prevSeqs) {
    String reply;
    // Replies are only logged on the PC, never sent to ntfy: the events they report (pause,
    // resume...) are already notified by checkStateStatus, and print start/end by checkJobLog
    // ("Print Started", "Print Finished/Cancelled"), so a reply would be a duplicate.
    if (httpGet("/rr_reply", reply, false)) {
      reply.trim();
      if (reply.length()) saveLastReply(reply);
    }
  }
  // Always remember the last value (alarm.py only did it after a change, so the first
  // change was never seen)
  prevSeqs = seqs;
  hasPrevSeqs = true;
}

// One `job` read per poll, used by the layer, the job log and the twin (via /api/spools).
// doc["result"] = the filtered job; false = no answer (prevFile and shared.job keep the last one).
bool readJob(JsonDocument& doc) {
  JsonDocument filter;
  JsonObject f = filter["result"].to<JsonObject>();
  f["file"]["fileName"] = true;
  f["file"]["filament"] = true;
  f["file"]["size"] = true;
  f["file"]["lastModified"] = true;
  f["filePosition"] = true;
  f["duration"] = true;
  f["layer"] = true;
  f["rawExtrusion"] = true;
  f["timesLeft"]["filament"] = true;
  f["build"]["objects"][0]["name"] = true;
  f["lastDuration"] = true;
  f["pauseDuration"] = true;
  if (!duetModel("job", "d99vno", doc, true, &filter) || !doc["result"].is<JsonObject>()) {
    prevHasLayer = false;  // same as the old separate job.layer request failing
    prevLayer = 0;
    return false;
  }
  JsonVariantConst job = doc["result"];
  prevHasLayer = job["layer"].is<long>();
  prevLayer = prevHasLayer ? job["layer"].as<long>() : 0;
  const char* fn = job["file"]["fileName"];
  prevFile = fn ? fn : "";
  xSemaphoreTake(stateLock, portMAX_DELAY);
  shared.hasLayer = prevHasLayer;
  shared.layer = prevLayer;
  shared.file = prevFile;
  shared.job.set(job);
  xSemaphoreGive(stateLock);
  return true;
}

// Belt Z (move.axes Z machinePosition), every poll: the twin's belt position and checkPartEdge
void readBeltZ() {
  JsonDocument filter;
  filter["result"][0]["letter"] = true;
  filter["result"][0]["machinePosition"] = true;
  JsonDocument doc;
  hasBeltZ = false;
  if (duetModel("move.axes", "d99vno", doc, true, &filter)) {
    for (JsonVariantConst a : doc["result"].as<JsonArrayConst>()) {
      const char* letter = a["letter"];
      if (letter && !strcmp(letter, "Z") && a["machinePosition"].is<double>()) {
        beltZ = a["machinePosition"].as<double>();
        hasBeltZ = true;
        break;
      }
    }
  }
  if (!hasBeltZ) return;  // keep the last value for the twin
  xSemaphoreTake(stateLock, portMAX_DELAY);
  shared.hasZ = true;
  shared.z = beltZ;
  xSemaphoreGive(stateLock);
}

// Belt Z (this poll's readBeltZ) belongs to the current print only from layer 1: during the start
// G-code (heating, G28) it still holds the previous print's position until its G92 Z0
bool jobZValid() { return hasBeltZ && prevHasLayer && prevLayer >= 1; }

// state.status: main indicator of pause/stop/halt (edge detection). Returns "" if unknown.
String checkStateStatus() {
  JsonDocument doc;
  bool ok = duetModel("state.status", "d99nfo", doc) && doc["result"].is<const char*>();
  String status = ok ? doc["result"].as<String>() : String();
  const String last = prevStatus;
  const char* slug = PRINTER_SHORT;
  // Polled every 10 s: "pausing" and "resuming" may or may not be seen. Normal end
  // (processing -> idle) and cancel are notified by checkJobLog, which knows the result.
  if (ok && status != last && last.length()) {
    if (status == "halted") {
      notify("Printer Halted", String(slug) + "\nstate " + last + " -> halted (emergency stop)",
             "urgent", "rotating_light");
    } else if (isPaused(status) && !isPaused(last)) {
      // Why: the Duet's replies just before the pause (filament error, M118 in the G-code...);
      // a pause from DWC / M25 usually has none
      pauseReason = recentReplyText();
      notify("Print Paused",
             String(slug) + "\nstate " + last + " -> " + status + "\nCurrent layer: " +
                 layerText() + "\n" +
                 (pauseReason.length() ? "Duet: " + pauseReason : String("No Duet message")),
             "high", "pause_button");
    } else if (status == "resuming" || (isPrinting(status) && isPaused(last))) {
      notify("Print Resuming", String(slug) + "\nstate " + last + " -> " + status, "default",
             "arrow_forward");
    } else if (isPrinting(last) && isStopped(status) && status != "idle") {
      notify("Print Stopped", String(slug) + "\nstate " + last + " -> " + status, "urgent",
             "octagonal_sign,warning");
    }
  }
  if (ok) prevStatus = status;
  Serial.printf("%s_state_status: %s\n", PRINTER_SLUG, ok ? status.c_str() : "None");

  xSemaphoreTake(stateLock, portMAX_DELAY);
  shared.online = ok;
  if (ok) {
    shared.status = status;
    shared.lastSeen = timeValid() ? time(nullptr) : 0;
  }
  xSemaphoreGive(stateLock);
  return ok ? status : String();
}

// ============================ Print Job Log ============================
struct Pause {
  time_t t = 0;
  bool hasZ = false, hasPct = false;
  double z = 0, pct = 0;  // belt Z (mm) and job % (filament) when the pause was seen
  double secs = -1;       // how long it lasted, -1 = still paused
  String reason;          // Duet replies just before it ("" = none)
};
const size_t MAX_PAUSES = 30;  // per job, the first ones are kept

struct JobLog {
  bool active = false;
  String file, base, key;
  long size = 0;  // job.file.size / lastModified: the twin's piece id
  String lastModified;
  time_t start = 0;
  time_t end = 0;      // 0 = running
  String result;       // finished / cancelled once ended (jobResult)
  long filePos = -1;   // job.filePosition at the last poll while running, -1 = unknown
  bool hasZ = false;   // last belt Z of the job (from layer 1)
  double lastZ = 0;
  std::vector<Pause> pauses;
  time_t pauseStart = 0;  // 0 = not paused
  double pausedTotal = 0;
  // Filament consumption: summed positive deltas of job.rawExtrusion
  bool hasSample = false;
  double firstSample = 0, lastRaw = 0, lastTime = 0, extruded = 0;
  double needed = 0;  // sum of job.file.filament (mm), 0 = unknown
  bool startedMidPrint = false;  // job already running at boot (first job read)
  bool edgeChecked = false;  // belt Z read at least once for this job
  bool edgeWarned = false;   // "part reaching the edge" handled for this job
  bool recordSent = false;   // "running" row sent to the PC's jobs database
} jobLog;

// Share of the G-code's filament the Duet extruded (job.rawExtrusion counts from the job start,
// so a print resumed mid-file stays well below this)
const double COMPLETE_MIN_FRACTION = 0.95;

void jobWrite(const String& line) {
  Serial.printf("[job] %s\n", line.c_str());
  pclogJobLine(jobLog.key, jobLog.base, line);
}

// Job log as JSON: /api/spools printer.job_log (the twin) and the PC's jobs database (/record)
void jobLogJson(const JobLog& j, JsonObject o) {
  o["file"] = j.file;
  o["size"] = j.size;
  if (j.lastModified.length()) o["last_modified"] = j.lastModified;
  else o["last_modified"] = nullptr;
  o["key"] = j.key;
  o["base"] = j.base;
  o["start"] = (long)j.start;
  o["mid_print"] = j.startedMidPrint;  // log started mid-print: earlier pauses unknown
  if (j.end) o["end"] = (long)j.end; else o["end"] = nullptr;
  if (j.result.length()) o["result"] = j.result; else o["result"] = nullptr;
  if (j.hasSample) o["extruded_mm"] = j.extruded; else o["extruded_mm"] = nullptr;
  if (j.needed > 0) o["filament_mm"] = j.needed; else o["filament_mm"] = nullptr;
  if (j.hasSample && j.needed > 0) o["percent"] = min(j.lastRaw / j.needed * 100, 100.0);
  else o["percent"] = nullptr;
  double paused = j.pausedTotal;
  if (j.pauseStart && !j.end && timeValid()) paused += difftime(time(nullptr), j.pauseStart);
  o["paused_s"] = lround(paused);
  if (j.hasZ) o["z"] = j.lastZ; else o["z"] = nullptr;
  JsonArray ps = o["pauses"].to<JsonArray>();
  for (const Pause& pz : j.pauses) {
    JsonObject x = ps.add<JsonObject>();
    x["t"] = (long)pz.t;
    if (pz.hasZ) x["z"] = pz.z; else x["z"] = nullptr;
    if (pz.hasPct) x["pct"] = pz.pct; else x["pct"] = nullptr;
    if (pz.secs >= 0) x["secs"] = lround(pz.secs); else x["secs"] = nullptr;
    x["reason"] = pz.reason;
  }
}

// Jobs database row on the PC: when the job starts and at each pause / resume (end null =
// running), and when it ends
void jobRecord() {
  JsonDocument doc;
  jobLogJson(jobLog, doc.to<JsonObject>());
  doc["job"] = jobLog.file;
  pclogRecord(doc);
}

// "0:/gcodes/My part.gcode" -> "My part.gcode"
String jobFileName(String fileName) {
  fileName.replace('\\', '/');
  return fileName.substring(fileName.lastIndexOf('/') + 1);
}

// "dir/My part.gcode" -> "My_part" (Path.stem + re.sub(r"[^\w.-]+", "_", ...))
String jobStem(String fileName) {
  fileName.replace('\\', '/');
  int slash = fileName.lastIndexOf('/');
  String name = fileName.substring(slash + 1);
  int dot = name.lastIndexOf('.');
  if (dot > 0) name = name.substring(0, dot);
  String out;
  bool inRun = false;
  for (size_t i = 0; i < name.length(); i++) {
    char c = name[i];
    if (isalnum((unsigned char)c) || c == '_' || c == '.' || c == '-') {
      out += c;
      inRun = false;
    } else if (!inRun) {
      out += '_';
      inRun = true;
    }
  }
  return out;
}

// duration = job.duration + job.pauseDuration: the time since the job really started
void jobLogStart(const String& fileName, double duration, time_t now) {
  // p1_243_2026-10-11_<job>.log (the PC adds _2, _3... if the same job prints again that day)
  jobLog = JobLog();
  jobLog.active = true;
  jobLog.file = fileName;
  jobLog.start = now - (time_t)duration;
  String slug = PRINTER_SLUG;
  String octet = slug.substring(slug.lastIndexOf('.') + 1);
  jobLog.base = String(PRINTER_KEY) + "_" + octet + "_" + fmtTime(jobLog.start, "%Y-%m-%d") + "_" +
                jobStem(fileName);
  jobLog.key = jobLog.base + "|" + String((long)jobLog.start);
  jobWrite("Job: " + fileName);
  jobWrite(String("Printer: ") + PRINTER_NAME + " (" + PRINTER_SLUG + ")");
  const char* note = duration > 2 * REQUEST_STATE_MS / 1000 ? "  (log started mid-print)" : "";
  jobWrite("START   " + fmtDt(jobLog.start) + note);
}

void jobLogResume(time_t now) {
  double paused = difftime(now, jobLog.pauseStart);
  jobLog.pausedTotal += paused;
  jobLog.pauseStart = 0;
  if (!jobLog.pauses.empty() && jobLog.pauses.back().secs < 0) jobLog.pauses.back().secs = paused;
  jobWrite("RESUME  " + fmtDt(now) + "  (paused " + fmtDuration(paused) + ")");
}

// Accumulate extruded filament (positive rawExtrusion deltas only; a drop = firmware reset)
void jobLogSample(double raw, time_t now) {
  double t = now;
  if (!jobLog.hasSample) {
    jobLog.hasSample = true;
    jobLog.firstSample = t;
  } else if (raw >= jobLog.lastRaw) {
    jobLog.extruded += raw - jobLog.lastRaw;
  }
  jobLog.lastRaw = raw;
  jobLog.lastTime = t;
}

// Average rate over printing time (paused time excluded) since the first sample
void jobLogConsumption() {
  if (!jobLog.hasSample) return;
  double active = jobLog.lastTime - jobLog.firstSample - jobLog.pausedTotal;
  char buf[96];
  int n = snprintf(buf, sizeof(buf), "FILAMENT CONSUMED %.2f m", jobLog.extruded / 1000);
  if (active > 0) {
    double rate = jobLog.extruded / active * 3600;  // mm/h
    double area = M_PI * pow(FILAMENT_DIAMETER / 2, 2);
    snprintf(buf + n, sizeof(buf) - n, " | avg %.2f m/h (%.1f cm3/h)", rate / 1000,
             rate * area / 1000);
  }
  jobWrite(buf);
}

void jobLogSave();
void jobLogClearSaved();

// finished = the G-code was read to its end (FILE_END_MARGIN) at the last poll before the end.
// Position unknown: the filament share decides (as the print time history does).
const char* jobResult() {
  if (jobLog.filePos >= 0 && jobLog.size > 0)
    return jobLog.size - jobLog.filePos <= FILE_END_MARGIN ? "finished" : "cancelled";
  bool complete = !jobLog.needed || !jobLog.hasSample ||
                  jobLog.lastRaw >= COMPLETE_MIN_FRACTION * jobLog.needed;
  return complete ? "finished" : "cancelled";
}

void jobLogEnd(JsonVariantConst job, time_t now) {
  if (jobLog.pauseStart) jobLogResume(now);
  jobLogConsumption();
  const char* result = jobResult();
  double total = job["lastDuration"].as<double>();
  if (!total) total = difftime(now, jobLog.start);
  jobWrite("END     " + fmtDt(now) + "  " + result + " | total " + fmtDuration(total) +
           " | paused " + fmtDuration(jobLog.pausedTotal));
  jobLog.end = now;
  jobLog.result = result;
  jobRecord();
  jobLogClearSaved();
  bool finished = !strcmp(result, "finished");
  // Print time history (PC): only prints run from start to end
  bool complete = !jobLog.needed || !jobLog.hasSample ||
                  jobLog.lastRaw >= COMPLETE_MIN_FRACTION * jobLog.needed;
  if (finished && complete) {
    String name = jobFileName(jobLog.file);
    int dot = name.lastIndexOf('.');
    if (dot > 0) name = name.substring(0, dot);
    pclogHistory(jobLog.key, name, jobLog.start, now, lround(jobLog.pausedTotal));
  } else if (finished) {
    Serial.printf("[job] not in history: extruded %.0f of %.0f mm (resumed mid-file?)\n",
                  jobLog.lastRaw, jobLog.needed);
  }
  const char* title = finished ? "Print Finished" : "Print Cancelled";
  notify(title,
         String(PRINTER_SHORT) + "\nJob: " + jobFileName(jobLog.file) +
             "\nTotal " + fmtDuration(total) + " | paused " + fmtDuration(jobLog.pausedTotal),
         finished ? "default" : "high", finished ? "white_check_mark" : "octagonal_sign");
  jobLog.active = false;
}

// ---------- Job log in NVS: survives a reboot, an OTA update or a USB flash ----------
// Saved when the job starts, its first record is sent, at each pause / resume and at the edge
// alert (a few writes per job); erased when it ends. At boot, a job still running on the Duet
// with the same file continues from it: same key and start, its pauses, filament (the next
// rawExtrusion delta covers the time the ESP32 was off), edge alert state.
const char* JOB_NVS = "joblog";
double jobDuetDuration = 0;  // job.duration at the last poll (printing time, pauses left out)

void jobLogSave() {
  JsonDocument d;
  d["f"] = jobLog.file;
  d["b"] = jobLog.base;
  d["k"] = jobLog.key;
  d["sz"] = jobLog.size;
  d["lm"] = jobLog.lastModified;
  d["s"] = (long)jobLog.start;
  if (jobLog.hasZ) d["z"] = jobLog.lastZ;
  d["pt"] = jobLog.pausedTotal;
  d["ps"] = (long)jobLog.pauseStart;
  if (jobLog.hasSample) {
    d["fs"] = jobLog.firstSample;
    d["lr"] = jobLog.lastRaw;
    d["lt"] = jobLog.lastTime;
  }
  d["ex"] = jobLog.extruded;
  d["nd"] = jobLog.needed;
  d["mp"] = jobLog.startedMidPrint;
  d["ew"] = jobLog.edgeWarned;
  d["fp"] = jobLog.filePos;
  d["du"] = jobDuetDuration;
  JsonArray ps = d["p"].to<JsonArray>();
  for (const Pause& pz : jobLog.pauses) {
    JsonObject x = ps.add<JsonObject>();
    x["t"] = (long)pz.t;
    if (pz.hasZ) x["z"] = pz.z;
    if (pz.hasPct) x["c"] = pz.pct;
    x["d"] = pz.secs;
    x["r"] = pz.reason;
  }
  String buf;
  serializeJson(d, buf);
  Preferences prefs;
  if (!prefs.begin(JOB_NVS, false)) return;
  size_t n = prefs.putBytes("log", buf.c_str(), buf.length());
  prefs.end();
  if (n != buf.length()) Serial.printf("[job] NVS save failed (%u bytes)\n", (unsigned)buf.length());
}

void jobLogClearSaved() {
  Preferences prefs;
  if (!prefs.begin(JOB_NVS, false)) return;
  if (prefs.isKey("log")) prefs.remove("log");
  prefs.end();
}

// The job log saved before this boot, if it is this Duet job (same file and it kept running:
// printing time not lower than when saved, start within 30 min of now - duration - pauses).
bool jobLogRestore(const String& fileName, JsonVariantConst job, time_t now) {
  Preferences prefs;
  if (!prefs.begin(JOB_NVS, true)) return false;
  size_t len = prefs.isKey("log") ? prefs.getBytesLength("log") : 0;
  String buf;
  if (len) {
    std::vector<char> raw(len);
    prefs.getBytes("log", raw.data(), len);
    buf = String(raw.data(), len);
  }
  prefs.end();
  JsonDocument d;
  if (!len || deserializeJson(d, buf)) return false;
  const char* lm = job["file"]["lastModified"];
  double dur = job["duration"] | 0.0;
  bool same = fileName == (d["f"] | "") && (long)(job["file"]["size"] | 0L) == (d["sz"] | 0L) &&
              String(lm ? lm : "") == (d["lm"] | "") && dur + 60 >= (d["du"] | 0.0);
  if (same && !job["pauseDuration"].isNull()) {
    double est = now - dur - job["pauseDuration"].as<double>();
    same = fabs(est - (d["s"] | 0L)) <= 1800;
  }
  if (!same) {
    Serial.printf("[job] saved job log is another job (%s), not restored\n", d["f"] | "");
    jobLogClearSaved();
    return false;
  }
  jobLog = JobLog();
  jobLog.active = true;
  jobLog.file = fileName;
  jobLog.base = d["b"] | "";
  jobLog.key = d["k"] | "";
  jobLog.size = d["sz"] | 0L;
  jobLog.lastModified = d["lm"] | "";
  jobLog.start = d["s"] | 0L;
  jobLog.hasZ = !d["z"].isNull();
  jobLog.lastZ = d["z"] | 0.0;
  jobLog.pausedTotal = d["pt"] | 0.0;
  jobLog.pauseStart = d["ps"] | 0L;
  jobLog.hasSample = !d["lr"].isNull();
  jobLog.firstSample = d["fs"] | 0.0;
  jobLog.lastRaw = d["lr"] | 0.0;
  jobLog.lastTime = d["lt"] | 0.0;
  jobLog.extruded = d["ex"] | 0.0;
  jobLog.needed = d["nd"] | 0.0;
  jobLog.startedMidPrint = d["mp"] | false;
  jobLog.edgeWarned = d["ew"] | false;
  jobLog.edgeChecked = true;
  jobLog.filePos = d["fp"] | -1L;
  jobLog.recordSent = true;  // the running record was sent before the reboot
  for (JsonObjectConst x : d["p"].as<JsonArrayConst>()) {
    Pause pz;
    pz.t = x["t"] | 0L;
    pz.hasZ = !x["z"].isNull();
    pz.z = x["z"] | 0.0;
    pz.hasPct = !x["c"].isNull();
    pz.pct = x["c"] | 0.0;
    pz.secs = x["d"] | -1.0;
    pz.reason = x["r"] | "";
    jobLog.pauses.push_back(pz);
  }
  jobWrite("RESTART " + fmtDt(now) + "  (ESP32 restarted, job log restored: " +
           String((unsigned)jobLog.pauses.size()) + " pauses)");
  return true;
}

// One log per print: START, every PAUSE/RESUME, END. A job = job.file.fileName not null.
// job = this poll's readJob() result (null if it failed).
void checkJobLog(const String& status, JsonVariantConst job) {
  if (!status.length() || !timeValid() || job.isNull()) return;
  time_t now = time(nullptr);
  const char* fn = job["file"]["fileName"];
  String fileName = fn ? fn : "";

  if (jobLog.active && (!fn || fileName != jobLog.file)) jobLogEnd(job, now);

  bool firstPoll = !jobPolled;
  jobPolled = true;
  if (!fn) {
    if (firstPoll) jobLogClearSaved();  // the saved job ended while the ESP32 was off
    return;
  }
  jobDuetDuration = job["duration"] | 0.0;
  bool changed = false;  // pause / resume this poll: save + record
  if (!jobLog.active && !(firstPoll && jobLogRestore(fileName, job, now))) {
    jobLogStart(fileName, jobDuetDuration + (job["pauseDuration"] | 0.0), now);
    jobLog.startedMidPrint = firstPoll;
    changed = true;
    if (!firstPoll)
      notify("Print Started",
             String(PRINTER_SHORT) + "\nJob: " + jobFileName(fileName),
             "default", "printer");
  }

  jobLog.size = job["file"]["size"] | 0L;
  const char* lm = job["file"]["lastModified"];
  jobLog.lastModified = lm ? lm : "";
  double needed = 0;
  for (JsonVariantConst v : job["file"]["filament"].as<JsonArrayConst>()) needed += v.as<double>();
  if (needed > 0) jobLog.needed = needed;
  if (jobZValid()) {
    jobLog.hasZ = true;
    jobLog.lastZ = beltZ;
  }

  if (isPaused(status) && !jobLog.pauseStart) {
    jobLog.pauseStart = now;
    String reason = pauseReason;
    reason.replace("\n", " | ");
    // Where it paused: belt Z (the twin draws the gantry plane there) and job % (filament)
    Pause pz;
    pz.t = now;
    pz.reason = reason.substring(0, 120);
    pz.hasZ = jobZValid();
    pz.z = beltZ;
    pz.hasPct = jobLog.needed > 0 && job["rawExtrusion"].is<double>();
    if (pz.hasPct) pz.pct = min(job["rawExtrusion"].as<double>() / jobLog.needed * 100, 100.0);
    if (jobLog.pauses.size() < MAX_PAUSES) jobLog.pauses.push_back(pz);
    char where[48] = "";
    if (pz.hasZ) snprintf(where, sizeof(where), "  Z %.1f mm", pz.z);
    if (pz.hasPct)
      snprintf(where + strlen(where), sizeof(where) - strlen(where), "  %.1f%%", pz.pct);
    jobWrite("PAUSE   " + fmtDt(now) + where + (reason.length() ? "  (" + reason + ")" : ""));
    pauseReason = "";
    changed = true;
  } else if (!isPaused(status) && jobLog.pauseStart) {
    jobLogResume(now);
    changed = true;
  }
  if (!job["rawExtrusion"].isNull()) jobLogSample(job["rawExtrusion"].as<double>(), now);
  if (!job["filePosition"].isNull()) jobLog.filePos = job["filePosition"].as<long>();
  // Jobs database (PC): after the first read (G-code filament total and mid_print known) and at
  // each pause / resume, so the pauses are there even if this job log is lost
  if (!jobLog.recordSent || changed) {
    jobLog.recordSent = true;
    jobRecord();
  }
  if (changed) jobLogSave();
}

// Copy of the job log for /api/spools (the web server runs on the other core). Kept after the
// job ends, until the next one starts: the twin shows it as finished and writes its report.
JobLog sharedJob;

void publishJob() {
  if (!jobLog.start) return;
  xSemaphoreTake(stateLock, portMAX_DELAY);
  sharedJob = jobLog;
  xSemaphoreGive(stateLock);
}

// Alert once per job when the belt has carried the first printed end close to the front edge
void checkPartEdge(const String& status) {
  if (!jobLog.active || jobLog.edgeWarned || !isPrinting(status)) return;
  // Not before the first layer (jobZValid; readJob and readBeltZ run first)
  if (!jobZValid()) return;
  const double z = beltZ;
  bool firstRead = !jobLog.edgeChecked;
  jobLog.edgeChecked = true;
  if (z < PRINTER_FRONT_MM - PART_EDGE_WARN_MM) return;
  jobLog.edgeWarned = true;
  jobLogSave();
  // Already past the edge on the first read of a job running at boot: don't announce it again
  if (firstRead && jobLog.startedMidPrint) return;
  char pos[48];
  snprintf(pos, sizeof(pos), "Belt Z: %.0f mm (edge at %.0f mm)", z, PRINTER_FRONT_MM);
  jobWrite(String("EDGE    ") + fmtDt(time(nullptr)) + "  " + pos);
  notify("Part Reaching Edge",
         String(PRINTER_SHORT) +
             "\nThe part is about to leave the printer: it will need a support behind soon",
         "high", "straight_ruler");
}

// Alert once per spool when the time left drops below FILAMENT_LOW_HOURS
void checkFilamentTime() {
  if (!cellsOk() || !spoolReady() || !timeValid()) return;
  uint32_t now = time(nullptr);
  for (int c = 0; c < NUM_CELLS; c++) {
    CellView v = spoolView(c, now);
    // Only spools that are actually being consumed (live rate). No reference-rate fallback:
    // we can't tell which of the two cells feeds the printer.
    if (!v.consuming) continue;  // idle or no live rate yet: keep the alert state as is
    if (!v.hasCurrent || !v.cfg.hasEmpty) continue;
    if (v.current + v.tensionOffset <= v.cfg.empty) continue;  // empty reel or no reel
    if (!v.hasLeftLive) continue;
    String cell = "cell" + String(c + 1);
    String problem = "filament_low:" + cell;
    if (v.leftLive < FILAMENT_LOW_HOURS) {
      long minutes = lround(v.leftLive * 60);
      char left[32];
      snprintf(left, sizeof(left), "%ldh %02ldmin", minutes / 60, minutes % 60);
      notifyOnce(problem, "Filament Low",
                 String(PRINTER_SHORT) + " " + cell + "\nTime left: " + left, "high", "warning");
    } else if (v.leftLive > FILAMENT_CLEAR_HOURS) {
      clearProblem(problem);
    }
  }
}

// "Duet Unreachable" when the Duet stops answering while something was going on (switched off
// or lost the network mid-print / while paused); "Duet Back Online" only after that alert.
// ok = this poll's state.status answered.
void checkDuetReachable(bool ok) {
  static int fails = 0;           // failed polls in a row
  static uint32_t failSince = 0;  // millis() of the first one
  static bool sent = false;       // "Duet Unreachable" sent for this outage
  static bool logged = false;     // outage without an alert logged
  const String problem = "duet_unreachable";
  if (ok) {
    if (sent) {
      clearProblem(problem);
      notify("Duet Back Online",
             String(PRINTER_SHORT) + "\nAnswering again after " +
                 fmtDuration((millis() - failSince) / 1000.0) + "\nState: " + prevStatus +
                 (prevFile.length() ? "\nJob: " + jobFileName(prevFile) : String("\nNo job")),
             "high", "white_check_mark");
    }
    fails = 0;
    sent = logged = false;
    return;
  }
  if (!fails++) failSince = millis();
  if (sent || fails < DUET_DOWN_POLLS || millis() - failSince < DUET_DOWN_MS) return;
  // Last known state (prevStatus / prevFile keep the last answered values)
  bool busy = isPrinting(prevStatus) || isPaused(prevStatus) || prevStatus == "resuming" ||
              prevFile.length();
  if (!busy) {
    if (!logged)
      Serial.printf("[duet] %s unreachable, last state %s without a job: no alert\n", PRINTER_SLUG,
                    prevStatus.length() ? prevStatus.c_str() : "unknown");
    logged = true;
    return;
  }
  sent = notifyOnce(problem, "Duet Unreachable",
                    String(PRINTER_SHORT) + "\nNo answer from the Duet for " +
                        fmtDuration((millis() - failSince) / 1000.0) +
                        " (switched off or network down)\nLast state: " + prevStatus +
                        (prevFile.length() ? "\nJob: " + jobFileName(prevFile) : String()),
                    "urgent", "rotating_light,electric_plug");
}

// ============================ Tasks ============================
void replyTask(void*) {
  for (;;) {
    if (WiFi.isConnected()) checkReply();
    vTaskDelay(pdMS_TO_TICKS(REQUEST_REPLY_MS));
  }
}

void stateTask(void*) {
  for (;;) {
    if (WiFi.isConnected()) {
      JsonDocument job;
      bool jobOk = readJob(job);  // first: the pause alert shows this poll's layer
      String status = checkStateStatus();
      checkDuetReachable(status.length() > 0);
      if (status.length()) readBeltZ();
      checkJobLog(status, jobOk ? job["result"].as<JsonVariantConst>() : JsonVariantConst());
      publishJob();
      checkPartEdge(status);
      checkFilamentTime();
    }
    vTaskDelay(pdMS_TO_TICKS(REQUEST_STATE_MS));
  }
}

}  // namespace

void printerBegin() {
  stateLock = xSemaphoreCreateMutex();
  notifiedLock = xSemaphoreCreateMutex();
  xTaskCreatePinnedToCore(replyTask, "reply", 8192, nullptr, 1, nullptr, 0);
  xTaskCreatePinnedToCore(stateTask, "state", 12288, nullptr, 1, nullptr, 0);
}

void printerStatusJson(JsonObject out) {
  xSemaphoreTake(stateLock, portMAX_DELAY);
  out["url"] = PRINTER_URL;
  out["online"] = shared.online;
  if (shared.status.length()) out["status"] = shared.status; else out["status"] = nullptr;
  if (shared.hasLayer) out["layer"] = shared.layer; else out["layer"] = nullptr;
  if (shared.file.length()) out["file"] = shared.file; else out["file"] = nullptr;
  if (shared.lastSeen) out["last_seen"] = shared.lastSeen; else out["last_seen"] = nullptr;
  // For the twin: its own clock (age = now - last_seen), raw job fields and belt Z
  if (timeValid()) out["now"] = (uint32_t)time(nullptr); else out["now"] = nullptr;
  if (shared.hasZ) out["z"] = shared.z; else out["z"] = nullptr;
  out["job"] = shared.job.as<JsonVariantConst>();
  // Job log: current job, or the last one (end != null) until the next starts
  const JobLog& j = sharedJob;
  if (!j.start) {
    out["job_log"] = nullptr;
  } else {
    jobLogJson(j, out["job_log"].to<JsonObject>());
  }
  xSemaphoreGive(stateLock);
}
