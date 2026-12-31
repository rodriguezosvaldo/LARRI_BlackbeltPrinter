// WiFi guard: the only code that connects / reconnects the WiFi (own task on core 0).
//   - lost link -> new attempt right away, then every WIFI_RETRY_MS (never over one in progress);
//     after WIFI_RADIO_CYCLE_FAILS failures the radio is switched off and on
//   - link up but no network (no IP, or no TCP connection to the gateway / printer for
//     WIFI_NO_NET_MS) is an outage too
//   - ESP.restart() after WIFI_RESTART_MS without the network (WIFI_RESTART_BACKOFF_MS after a
//     restart that didn't help, until WIFI_STABLE_MS up), never during a calibration or an update;
//     pending PC logs are saved to NVS first (pclogSavePending)
//   - after a reconnection: mDNS restarted, web server checked (restarted by loop() if it doesn't
//     answer)
//   - last WIFI_DIAG_MAX outages kept in NVS, served with the current state at GET /api/wifi
#pragma once
#include <Arduino.h>

void wifiGuardBegin();         // WiFi setup + guard task (from setup())
bool wifiGuardTakeWebRestart();  // loop(): true once when the web server didn't answer
String wifiGuardJson();        // GET /api/wifi
