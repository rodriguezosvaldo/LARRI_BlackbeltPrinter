#include "wifi_guard.h"

#include <ArduinoJson.h>
#include <ESPmDNS.h>
#include <Preferences.h>
#include <WiFi.h>
#include <errno.h>
#include <esp_system.h>
#include <esp_timer.h>
#include <lwip/sockets.h>

#include "cells.h"
#include "config.h"
#include "pclog.h"
#include "util.h"
#include "web.h"

namespace {

enum : uint8_t { KIND_NO_WIFI = 0, KIND_NO_NETWORK = 1 };
enum : uint8_t { END_ONGOING = 0, END_SELF = 1, END_RESTART = 2, END_RESET = 3 };
enum : uint8_t { FLAG_NO_IP = 1, FLAG_NO_NETWORK = 2 };

// One outage, stored as raw bytes in NVS (layout versioned by DIAG_VERSION)
struct Outage {
  uint32_t start = 0;        // unix time, 0 = clock not set yet
  uint32_t startUptime = 0;  // s since boot
  uint32_t secs = 0;         // duration, set when it ends
  uint32_t heapFree = 0, heapMin = 0, heapLargest = 0;  // at the start
  uint16_t retries = 0;      // connection attempts started by the guard
  uint8_t radioCycles = 0;   // radio switched off / on
  uint8_t reason = 0;        // first disconnect reason (wifi_err_reason_t), 0 = none
  uint8_t lastReason = 0;    // last disconnect reason seen during it
  uint8_t kind = KIND_NO_WIFI;
  uint8_t end = END_ONGOING;
  uint8_t atBoot = 0;        // began at boot (no network since the start)
  uint8_t flags = 0;         // FLAG_NO_IP: associated without a DHCP address; FLAG_NO_NETWORK:
                             // link up but gateway / printer unreachable, at any time during it
  int8_t rssi = 0;           // last RSSI / channel / BSSID while connected (channel 0 = never)
  uint8_t channel = 0;
  uint8_t bssid[6] = {};
};
const uint8_t DIAG_VERSION = 1;
const char* NVS_NS = "wifidiag";

// ---- Shared with the web server (GET /api/wifi), under lock; written only by the guard task ----
SemaphoreHandle_t lock;
Outage diag[WIFI_DIAG_MAX];
uint8_t diagCount = 0, diagNext = 0;
uint8_t restarts = 0;          // guard restarts in a row without WIFI_STABLE_MS of network (NVS)
bool inOutage = true;          // boot counts as an outage until the network works
bool outageRecorded = false;   // current outage stored in diag / NVS
int outageIdx = -1;
Outage cur;                    // current outage
uint32_t outageStartMs = 0;
uint32_t upSinceMs = 0;
bool hasProbeOk = false;
uint32_t lastProbeOkMs = 0;
int8_t lastRssi = 0;
uint8_t lastChannel = 0;
uint8_t lastBssid[6] = {};
IPAddress lastIp, lastGateway;
const char* statusName = "connecting";
bool mdnsOn = false;
bool webOk = true;
bool restartHeld = false;      // restart due but waiting for a calibration / update

volatile bool webRestartWanted = false;  // read by loop()

// ---- WiFi event callback (WiFi event task): only counters / flags, under evMux ----
portMUX_TYPE evMux = portMUX_INITIALIZER_UNLOCKED;
uint32_t evDisconnects = 0;  // disconnect events, our own disconnect() (ASSOC_LEAVE) left out
uint8_t evReason = 0;        // reason of the last one
bool evAssociated = false;   // associated to the AP (with or without an IP)

void onWifiEvent(arduino_event_id_t event, arduino_event_info_t info) {
  if (event == ARDUINO_EVENT_WIFI_STA_CONNECTED) {
    portENTER_CRITICAL(&evMux);
    evAssociated = true;
    portEXIT_CRITICAL(&evMux);
  } else if (event == ARDUINO_EVENT_WIFI_STA_DISCONNECTED) {
    uint8_t r = info.wifi_sta_disconnected.reason;
    portENTER_CRITICAL(&evMux);
    evAssociated = false;
    if (r != WIFI_REASON_ASSOC_LEAVE) {
      evDisconnects++;
      evReason = r;
    }
    portEXIT_CRITICAL(&evMux);
  }
}

struct Ev {
  uint32_t disconnects;
  uint8_t reason;
  bool associated;
};
Ev readEv() {
  portENTER_CRITICAL(&evMux);
  Ev e{evDisconnects, evReason, evAssociated};
  portEXIT_CRITICAL(&evMux);
  return e;
}

// ---- Guard task state (guard task only) ----
bool attemptActive = false;
uint32_t attemptStartMs = 0;  // 0 = start the next attempt now
uint32_t attemptDisc = 0;     // evDisconnects when it started
int fails = 0;                // failed attempts since the last radio cycle / recovery
uint32_t seenDisc = 0;        // evDisconnects already looked at
bool linkPrev = false;
uint32_t linkUpMs = 0;
bool probeOkSinceLink = false;
uint32_t lastProbeMs = 0;

const char* reasonName(uint8_t r) { return WiFi.disconnectReasonName((wifi_err_reason_t)r); }

const char* resetReasonName(esp_reset_reason_t r) {
  switch (r) {
    case ESP_RST_POWERON:   return "power_on";
    case ESP_RST_EXT:       return "external_pin";
    case ESP_RST_SW:        return "software (ESP.restart)";
    case ESP_RST_PANIC:     return "panic";
    case ESP_RST_INT_WDT:   return "interrupt_watchdog";
    case ESP_RST_TASK_WDT:  return "task_watchdog";
    case ESP_RST_WDT:       return "other_watchdog";
    case ESP_RST_DEEPSLEEP: return "deep_sleep";
    case ESP_RST_BROWNOUT:  return "brownout";
    case ESP_RST_SDIO:      return "sdio";
    default:                return "unknown";
  }
}

// ---------------------------- NVS ----------------------------
void diagSave() {  // caller holds lock
  Preferences p;
  if (!p.begin(NVS_NS, false)) {
    Serial.println("[wifi] NVS open failed, diagnostics not saved");
    return;
  }
  p.putUChar("ver", DIAG_VERSION);
  if (p.putBytes("log", diag, sizeof(diag)) != sizeof(diag))
    Serial.println("[wifi] NVS write failed, diagnostics not saved");
  p.putUChar("next", diagNext);
  p.putUChar("count", diagCount);
  p.putUChar("restarts", restarts);
  p.end();
}

void diagLoad() {
  Preferences p;
  if (!p.begin(NVS_NS, false)) return;
  if (p.getUChar("ver", 0) == DIAG_VERSION && p.getBytesLength("log") == sizeof(diag)) {
    p.getBytes("log", diag, sizeof(diag));
    diagCount = min<uint8_t>(p.getUChar("count", 0), WIFI_DIAG_MAX);
    diagNext = p.getUChar("next", 0) % WIFI_DIAG_MAX;
  }
  restarts = p.getUChar("restarts", 0);
  p.end();
  // An outage still open at boot ended with a reset the guard didn't make (power, crash, flash)
  bool fixed = false;
  for (int i = 0; i < diagCount; i++) {
    if (diag[i].end == END_ONGOING) {
      diag[i].end = END_RESET;
      fixed = true;
    }
  }
  if (fixed) diagSave();
}

// Current outage -> new slot of the ring + NVS (once, when the outage starts). Caller holds lock.
void outageOpen() {
  outageIdx = diagNext;
  diag[diagNext] = cur;
  diagNext = (diagNext + 1) % WIFI_DIAG_MAX;
  if (diagCount < WIFI_DIAG_MAX) diagCount++;
  outageRecorded = true;
  diagSave();
}

// Copy the current outage to its slot (RAM only). Caller holds lock.
void outageSync() {
  if (outageRecorded && outageIdx >= 0) diag[outageIdx] = cur;
}

// ---------------------------- Checks ----------------------------
// TCP connect to ip:port: true if it connected or was refused (the host answered)
bool tcpReachable(IPAddress ip, uint16_t port) {
  if (!(uint32_t)ip) return false;
  int s = lwip_socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
  if (s < 0) return false;
  lwip_fcntl(s, F_SETFL, lwip_fcntl(s, F_GETFL, 0) | O_NONBLOCK);
  sockaddr_in a = {};
  a.sin_family = AF_INET;
  a.sin_port = htons(port);
  a.sin_addr.s_addr = (uint32_t)ip;
  bool ok = false;
  if (lwip_connect(s, (sockaddr*)&a, sizeof(a)) == 0) {
    ok = true;
  } else if (errno == EINPROGRESS) {
    fd_set w;
    FD_ZERO(&w);
    FD_SET(s, &w);
    timeval tv = {(long)(WIFI_PROBE_TIMEOUT_MS / 1000), (long)(WIFI_PROBE_TIMEOUT_MS % 1000) * 1000};
    if (lwip_select(s + 1, nullptr, &w, nullptr, &tv) > 0) {
      int err = 0;
      socklen_t len = sizeof(err);
      lwip_getsockopt(s, SOL_SOCKET, SO_ERROR, &err, &len);
      ok = err == 0 || err == ECONNREFUSED || err == ECONNRESET;
    }
  } else {
    ok = errno == ECONNREFUSED || errno == ECONNRESET;
  }
  lwip_close(s);
  return ok;
}

// The LAN works: the gateway or the printer answers a TCP connection (not the PC or internet)
bool networkReachable() {
  if (tcpReachable(WiFi.gatewayIP(), 80)) return true;
  IPAddress printer;
  return printer.fromString(PRINTER_SLUG) && tcpReachable(printer, 80);
}

// The web server (loop()) answers an HTTP request on this ESP32's own address
bool webAnswers() {
  WiFiClient c;
  if (!c.connect(WiFi.localIP(), 80, 2000)) return false;
  c.print("GET /data HTTP/1.0\r\nHost: localhost\r\n\r\n");
  uint32_t t0 = millis();
  bool ok = false;
  while (millis() - t0 < 3000) {
    if (c.available()) {
      ok = c.readStringUntil('\n').startsWith("HTTP/1.");
      break;
    }
    if (!c.connected()) break;
    vTaskDelay(pdMS_TO_TICKS(20));
  }
  c.stop();
  return ok;
}

void sampleRadio() {
  int8_t rssi = WiFi.RSSI();
  uint8_t ch = WiFi.channel();
  uint8_t* b = WiFi.BSSID();
  IPAddress ip = WiFi.localIP(), gw = WiFi.gatewayIP();
  xSemaphoreTake(lock, portMAX_DELAY);
  lastRssi = rssi;
  lastChannel = ch;
  if (b) memcpy(lastBssid, b, 6);
  lastIp = ip;
  lastGateway = gw;
  xSemaphoreGive(lock);
}

// ---------------------------- Actions ----------------------------
void radioOn() {
  WiFi.persistent(false);         // don't rewrite the WiFi config in flash at every attempt
  WiFi.setAutoReconnect(false);   // this module is the only one reconnecting
  WiFi.setHostname(HOSTNAME);
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);           // no modem sleep: fewer missed beacons / dropped links
}

void startAttempt() {
  if (fails >= WIFI_RADIO_CYCLE_FAILS) {
    Serial.printf("[wifi] %d failed attempts: radio off / on\n", fails);
    WiFi.mode(WIFI_OFF);
    vTaskDelay(pdMS_TO_TICKS(500));
    radioOn();
    fails = 0;
    xSemaphoreTake(lock, portMAX_DELAY);
    if (cur.radioCycles < 255) cur.radioCycles++;
    outageSync();
    xSemaphoreGive(lock);
  } else {
    WiFi.disconnect();  // drops a half-done association (its ASSOC_LEAVE event is ignored)
    vTaskDelay(pdMS_TO_TICKS(100));
  }
  attemptDisc = readEv().disconnects;
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  attemptActive = true;
  attemptStartMs = millis() | 1;
  xSemaphoreTake(lock, portMAX_DELAY);
  if (cur.retries < 65535) cur.retries++;
  outageSync();
  xSemaphoreGive(lock);
}

void startOutage(uint8_t kind, uint8_t reason, uint32_t now) {
  xSemaphoreTake(lock, portMAX_DELAY);
  cur = Outage();
  cur.start = timeValid() ? time(nullptr) : 0;
  cur.startUptime = esp_timer_get_time() / 1000000;
  cur.heapFree = ESP.getFreeHeap();
  cur.heapMin = ESP.getMinFreeHeap();
  cur.heapLargest = ESP.getMaxAllocHeap();
  cur.kind = kind;
  cur.reason = cur.lastReason = reason;
  if (kind == KIND_NO_NETWORK) cur.flags |= FLAG_NO_NETWORK;
  cur.rssi = lastRssi;
  cur.channel = lastChannel;
  memcpy(cur.bssid, lastBssid, 6);
  inOutage = true;
  outageStartMs = now;
  restartHeld = false;
  outageOpen();
  statusName = kind == KIND_NO_NETWORK ? "connected_no_network" : "no_wifi";
  xSemaphoreGive(lock);
  fails = 0;
  attemptActive = false;
  attemptStartMs = 0;  // first attempt right away
}

// After a reconnection: mDNS restarted (its interface may be new after a radio cycle), web
// server checked from here; if it doesn't answer, loop() restarts it and it is checked again.
void afterReconnect() {
  if (mdnsOn) MDNS.end();
  bool mdns = MDNS.begin(HOSTNAME);
  if (mdns) MDNS.addService("http", "tcp", 80);
  vTaskDelay(pdMS_TO_TICKS(300));
  bool web = webAnswers();
  if (!web) {
    Serial.println("[wifi] web server not answering: restarting it");
    webRestartWanted = true;
    vTaskDelay(pdMS_TO_TICKS(1500));
    web = webAnswers();
  }
  xSemaphoreTake(lock, portMAX_DELAY);
  mdnsOn = mdns;
  webOk = web;
  xSemaphoreGive(lock);
  Serial.printf("[wifi] mDNS %s, web server %s\n", mdns ? "started" : "FAILED",
                web ? "answering" : "NOT answering");
}

void endOutage(uint32_t now) {
  bool wasBoot;
  uint32_t secs = (now - outageStartMs) / 1000;
  uint16_t tries;
  uint8_t cycles;
  xSemaphoreTake(lock, portMAX_DELAY);
  cur.secs = secs;
  cur.end = END_SELF;
  wasBoot = cur.atBoot && !outageRecorded;
  tries = cur.retries;
  cycles = cur.radioCycles;
  if (outageRecorded) {
    outageSync();
    diagSave();
  }
  inOutage = false;
  outageRecorded = false;
  outageIdx = -1;
  upSinceMs = now;
  restartHeld = false;
  statusName = "connected";
  xSemaphoreGive(lock);
  fails = 0;
  if (!wasBoot)
    Serial.printf("[wifi] network back after %s (%u attempts, %u radio cycles)\n",
                  fmtDuration(secs).c_str(), tries, cycles);
  Serial.print("[wifi] connected, dashboard at http://");
  Serial.print(WiFi.localIP());
  Serial.printf("/  (or http://%s.local/), raw data at /data\n", HOSTNAME);
  afterReconnect();
}

void restartNow(uint32_t now) {
  xSemaphoreTake(lock, portMAX_DELAY);
  cur.secs = (now - outageStartMs) / 1000;
  cur.end = END_RESTART;
  if (outageRecorded) {
    outageSync();
  } else {  // a boot outage not stored yet: its slot, saved below with the rest
    diag[diagNext] = cur;
    diagNext = (diagNext + 1) % WIFI_DIAG_MAX;
    if (diagCount < WIFI_DIAG_MAX) diagCount++;
  }
  if (restarts < 255) restarts++;
  diagSave();
  uint8_t n = restarts;
  xSemaphoreGive(lock);
  int saved = pclogSavePending();
  Serial.printf("[wifi] no network for %s: restarting (%u in a row), %d pending PC logs saved\n",
                fmtDuration((now - outageStartMs) / 1000.0).c_str(), n, saved);
  Serial.flush();
  vTaskDelay(pdMS_TO_TICKS(200));
  ESP.restart();
}

void step() {
  uint32_t now = millis();
  Ev ev = readEv();
  bool link = WiFi.status() == WL_CONNECTED && (uint32_t)WiFi.localIP() != 0;
  bool newDisc = ev.disconnects != seenDisc;
  seenDisc = ev.disconnects;
  if (newDisc) {
    xSemaphoreTake(lock, portMAX_DELAY);
    if (inOutage) {
      if (!cur.reason) cur.reason = ev.reason;
      cur.lastReason = ev.reason;
      outageSync();
    }
    xSemaphoreGive(lock);
  }

  // Outcome of the attempt in progress
  if (attemptActive && !link) {
    bool failed = ev.disconnects != attemptDisc;
    if (failed || now - attemptStartMs >= WIFI_CONNECT_TIMEOUT_MS) {
      attemptActive = false;
      fails++;
      xSemaphoreTake(lock, portMAX_DELAY);
      if (!failed && ev.associated) cur.flags |= FLAG_NO_IP;  // associated, DHCP never answered
      outageSync();
      statusName = "no_wifi";
      xSemaphoreGive(lock);
      Serial.printf("[wifi] attempt failed: %s\n",
                    failed ? reasonName(ev.reason)
                           : (ev.associated ? "associated but no IP (DHCP)" : "timeout"));
    }
  }

  // A boot without network is stored once it lasts WIFI_RETRY_MS (the core's own retry of the
  // first connection fails the first attempt at almost every boot, then connects at once)
  if (inOutage && !outageRecorded && now - outageStartMs >= WIFI_RETRY_MS) {
    xSemaphoreTake(lock, portMAX_DELAY);
    outageOpen();
    xSemaphoreGive(lock);
  }

  if (link && !linkPrev) {
    attemptActive = false;
    linkUpMs = now;
    probeOkSinceLink = false;
    lastProbeMs = 0;
  }
  linkPrev = link;

  if (link) {
    // Probe the LAN: every WIFI_PROBE_MS, every 5 s until it worked after a (re)connection
    if (!lastProbeMs || now - lastProbeMs >= (probeOkSinceLink ? WIFI_PROBE_MS : 5000)) {
      sampleRadio();
      bool ok = networkReachable();
      now = millis();
      lastProbeMs = now | 1;
      if (ok) {
        probeOkSinceLink = true;
        xSemaphoreTake(lock, portMAX_DELAY);
        hasProbeOk = true;
        lastProbeOkMs = now;
        xSemaphoreGive(lock);
      }
    }
    uint32_t lastOk = probeOkSinceLink ? lastProbeOkMs : linkUpMs;
    bool healthy = probeOkSinceLink && now - lastProbeOkMs < WIFI_NO_NET_MS;
    bool noNet = now - lastOk >= WIFI_NO_NET_MS;
    if (healthy && inOutage) {
      endOutage(now);
    } else if (noNet) {
      if (!inOutage) {
        Serial.printf("[wifi] connected but gateway and printer unreachable for %lu s: reconnecting\n",
                      WIFI_NO_NET_MS / 1000);
        startOutage(KIND_NO_NETWORK, 0, now);
      } else {
        Serial.println("[wifi] reconnected but still no network: reconnecting again");
        fails++;
        xSemaphoreTake(lock, portMAX_DELAY);
        cur.flags |= FLAG_NO_NETWORK;
        statusName = "connected_no_network";
        if (!outageRecorded) {  // boot: linked at once, but the LAN never answered
          cur.kind = KIND_NO_NETWORK;
          outageOpen();
        } else {
          outageSync();
        }
        xSemaphoreGive(lock);
        attemptStartMs = 0;
      }
      WiFi.disconnect();  // force a new association
      for (int i = 0; i < 20 && WiFi.status() == WL_CONNECTED; i++) vTaskDelay(pdMS_TO_TICKS(100));
      linkPrev = false;
      return;
    }
  } else if (!inOutage) {
    // Lost the link
    Serial.printf("[wifi] disconnected: %s\n", newDisc ? reasonName(ev.reason) : "link down");
    startOutage(KIND_NO_WIFI, newDisc ? ev.reason : 0, now);
  }

  if (!inOutage) {
    if (restarts && now - upSinceMs >= WIFI_STABLE_MS) {
      xSemaphoreTake(lock, portMAX_DELAY);
      restarts = 0;
      diagSave();
      xSemaphoreGive(lock);
      Serial.printf("[wifi] network stable for %lu min: next restart after %lu min again\n",
                    WIFI_STABLE_MS / 60000, WIFI_RESTART_MS / 60000);
    }
    return;
  }

  // In an outage: next attempt (never over one in progress)
  if (!link && !attemptActive && (!attemptStartMs || now - attemptStartMs >= WIFI_RETRY_MS))
    startAttempt();

  // Restart when it lasts too long, except during a calibration / firmware update
  uint32_t limit = restarts ? WIFI_RESTART_BACKOFF_MS : WIFI_RESTART_MS;
  if (now - outageStartMs >= limit) {
    if (calibRunning() || otaBusy()) {
      if (!restartHeld) Serial.println("[wifi] restart due, waiting for the calibration / update to end");
      xSemaphoreTake(lock, portMAX_DELAY);
      restartHeld = true;
      xSemaphoreGive(lock);
    } else {
      restartNow(now);
    }
  }
}

void guardTask(void*) {
  for (;;) {
    step();
    vTaskDelay(pdMS_TO_TICKS(250));
  }
}

void bssidText(const uint8_t* b, char* out, size_t n) {
  snprintf(out, n, "%02X:%02X:%02X:%02X:%02X:%02X", b[0], b[1], b[2], b[3], b[4], b[5]);
}

void outageJson(const Outage& o, JsonObject x, bool ongoing, uint32_t nowMs) {
  if (o.start) {
    x["start"] = fmtTime(o.start, "%Y-%m-%d %H:%M:%S");
    x["start_unix"] = o.start;
  } else {
    x["start"] = nullptr;
    x["start_unix"] = nullptr;
  }
  x["start_uptime_s"] = o.startUptime;
  if (ongoing) x["secs"] = (nowMs - outageStartMs) / 1000;
  else if (o.end == END_RESET) x["secs"] = nullptr;  // reset during it: unknown
  else x["secs"] = o.secs;
  x["kind"] = o.kind == KIND_NO_NETWORK ? "connected_no_network" : "no_wifi";
  x["at_boot"] = (bool)o.atBoot;
  x["no_ip_seen"] = (bool)(o.flags & FLAG_NO_IP);
  x["no_network_seen"] = (bool)(o.flags & FLAG_NO_NETWORK);
  x["reason"] = o.reason;
  if (o.reason) x["reason_name"] = reasonName(o.reason); else x["reason_name"] = nullptr;
  x["last_reason"] = o.lastReason;
  if (o.lastReason) x["last_reason_name"] = reasonName(o.lastReason);
  else x["last_reason_name"] = nullptr;
  if (o.channel) {
    char b[18];
    bssidText(o.bssid, b, sizeof(b));
    x["rssi"] = o.rssi;
    x["channel"] = o.channel;
    x["bssid"] = b;
  } else {
    x["rssi"] = nullptr;
    x["channel"] = nullptr;
    x["bssid"] = nullptr;
  }
  x["retries"] = o.retries;
  x["radio_cycles"] = o.radioCycles;
  static const char* const ENDS[] = {"ongoing", "self", "restart", "reset"};
  x["recovery"] = ongoing ? "ongoing" : ENDS[o.end < 4 ? o.end : 0];
  x["heap_free"] = o.heapFree;
  x["heap_min"] = o.heapMin;
  x["heap_largest"] = o.heapLargest;
}

}  // namespace

void wifiGuardBegin() {
  lock = xSemaphoreCreateMutex();
  diagLoad();
  WiFi.onEvent(onWifiEvent);
  radioOn();
  cur.atBoot = 1;
  cur.heapFree = ESP.getFreeHeap();
  cur.heapMin = ESP.getMinFreeHeap();
  cur.heapLargest = ESP.getMaxAllocHeap();
  outageStartMs = millis();
  attemptDisc = readEv().disconnects;
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  attemptActive = true;
  attemptStartMs = millis() | 1;
  cur.retries = 1;
  if (restarts)
    Serial.printf("[wifi] %u restart(s) in a row without network: next one after %lu min\n",
                  restarts, WIFI_RESTART_BACKOFF_MS / 60000);
  xTaskCreatePinnedToCore(guardTask, "wifi", 8192, nullptr, 1, nullptr, 0);
}

bool wifiGuardTakeWebRestart() {
  if (!webRestartWanted) return false;
  webRestartWanted = false;
  return true;
}

String wifiGuardJson() {
  JsonDocument d;
  uint32_t now = millis();
  esp_reset_reason_t rr = esp_reset_reason();
  d["uptime_s"] = (uint32_t)(esp_timer_get_time() / 1000000);
  d["reset_reason"] = (int)rr;
  d["reset_reason_name"] = resetReasonName(rr);
  d["hostname"] = HOSTNAME;
  JsonObject heap = d["heap"].to<JsonObject>();
  heap["free"] = ESP.getFreeHeap();
  heap["min"] = ESP.getMinFreeHeap();
  heap["largest"] = ESP.getMaxAllocHeap();

  xSemaphoreTake(lock, portMAX_DELAY);
  d["status"] = statusName;
  d["ip"] = lastIp.toString();
  d["gateway"] = lastGateway.toString();
  if (lastChannel) {
    char b[18];
    bssidText(lastBssid, b, sizeof(b));
    d["rssi"] = lastRssi;
    d["channel"] = lastChannel;
    d["bssid"] = b;
  } else {
    d["rssi"] = nullptr;
    d["channel"] = nullptr;
    d["bssid"] = nullptr;
  }
  if (inOutage) d["up_s"] = nullptr; else d["up_s"] = (now - upSinceMs) / 1000;
  if (hasProbeOk) d["last_probe_ok_s"] = (now - lastProbeOkMs) / 1000;
  else d["last_probe_ok_s"] = nullptr;
  d["mdns"] = mdnsOn;
  d["web_ok"] = webOk;
  d["restarts_in_a_row"] = restarts;
  uint32_t limit = restarts ? WIFI_RESTART_BACKOFF_MS : WIFI_RESTART_MS;
  d["restart_after_s"] = limit / 1000;
  if (inOutage) {
    uint32_t el = now - outageStartMs;
    d["restart_in_s"] = el >= limit ? 0 : (limit - el) / 1000;
    d["restart_held"] = restartHeld;
    outageJson(cur, d["outage"].to<JsonObject>(), true, now);
  } else {
    d["restart_in_s"] = nullptr;
    d["restart_held"] = false;
    d["outage"] = nullptr;
  }
  JsonArray arr = d["outages"].to<JsonArray>();  // newest first
  for (int i = 0; i < diagCount; i++) {
    int idx = (diagNext - 1 - i + 2 * WIFI_DIAG_MAX) % WIFI_DIAG_MAX;
    bool ongoing = inOutage && outageRecorded && idx == outageIdx;
    outageJson(ongoing ? cur : diag[idx], arr.add<JsonObject>(), ongoing, now);
  }
  xSemaphoreGive(lock);
  String out;
  serializeJson(d, out);
  return out;
}
