// Printer monitor running entirely on the ESP32 (one per printer, PRINTER_NUM picks which):
//   - load cells (HX711) + on-board calibration                      cells.cpp
//   - spool monitor: live consumption rate and time left             spool.cpp
//   - printer monitor: Duet polling, ntfy alerts, job logs           printer.cpp, ntfy.cpp
//   - dashboard and JSON API on port 80                              web.cpp, pages.h
//   - logs / CSV sent to the PC running log_server.py (optional)     pclog.cpp
//   - WiFi (re)connection, restart without network, diagnostics      wifi_guard.cpp
//
// Tasks: loop() (core 1) = web server, HX711 reads.
//        core 0 = "reply" (seqs.reply every 0.5 s), "state" (every 10 s), "net" (ntfy + PC),
//                 "wifi" (WiFi guard).
#include <Arduino.h>
#include <WiFi.h>

#include "cells.h"
#include "config.h"
#include "ntfy.h"
#include "pclog.h"
#include "printer.h"
#include "spool.h"
#include "util.h"
#include "web.h"
#include "wifi_guard.h"

namespace {

// Sends queued notifications and PC logs. First, once the clock is set, reloads the last
// RATE_WINDOW of load-cell readings from the PC so a reboot doesn't reset the live rate.
void netTask(void*) {
  bool historyDone = false;
  for (;;) {
    if (WiFi.isConnected()) {
      if (!historyDone && timeValid()) {
        int n = pclogLoadHistory();
        if (n >= 0) Serial.printf("[spool] reloaded %d readings from the PC\n", n);
        else if (pclogEnabled()) Serial.println("[spool] PC not reachable, live rate starts empty");
        spoolSetReady();
        historyDone = true;
      }
      ntfyProcess();
      pclogProcess();
    }
    vTaskDelay(pdMS_TO_TICKS(200));
  }
}

}  // namespace

void setup() {
  Serial.begin(115200);
  Serial.printf("\n%s monitor (%s) starting\n", PRINTER_LABEL, PRINTER_URL);

  cellsBegin();
  spoolBegin();
  ntfyBegin();
  pclogBegin();

  wifiGuardBegin();  // WiFi, mDNS and reconnection (wifi_guard.cpp)
  configTzTime(TIMEZONE, "pool.ntp.org", "time.nist.gov");

  webBegin();
  printerBegin();
  xTaskCreatePinnedToCore(netTask, "net", 12288, nullptr, 1, nullptr, 0);
  if (!pclogEnabled()) Serial.println("[pclog] LOG_SERVER_URL not set: logs are not saved");
}

void loop() {
  webLoop();
  cellsLoop();
  if (wifiGuardTakeWebRestart()) webRestart();
}
