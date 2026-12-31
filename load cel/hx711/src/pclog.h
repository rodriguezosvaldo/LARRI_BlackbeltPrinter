// Logs sent to the PC running log_server.py (LOG_SERVER_URL in secrets.h): job log lines,
// printer replies and load-cell readings (CSV). Everything is queued in RAM and sent from the
// network task; if the PC is down it retries later (oldest CSV rows dropped past PCLOG_MAX_ROWS).
#pragma once
#include <Arduino.h>
#include <ArduinoJson.h>

bool pclogEnabled();
void pclogBegin();

// key = unique id of the print (base + start time); the PC picks the file name from base
void pclogJobLine(const String& key, const String& base, const String& line);
// One row of logs/print_time_history.csv, sent when a print completes (the PC derives the part)
void pclogHistory(const String& key, const String& job, uint32_t start, uint32_t end,
                  uint32_t paused);
// One row of the PC's jobs database (logs/jobs.db): the job log JSON (+ "job"); adds "printer"
void pclogRecord(JsonDocument& doc);
void pclogReply(const String& line);
void pclogCells(uint32_t t, long c1, long c2);

void pclogProcess();  // network task: send what's pending

// Before a restart without network (WiFi guard): the pending job-log lines, print-time history
// rows and the last jobs-database record of each job go to NVS (at most PCLOG_NVS_MAX bytes,
// oldest dropped); pclogBegin() queues them again at boot. Replies and load-cell rows are not
// kept. Returns the number of events saved.
int pclogSavePending();

// Reloads the last RATE_WINDOW of readings from the PC into the spool history.
// Returns the number of rows loaded, or -1 if the PC could not be reached.
int pclogLoadHistory();
