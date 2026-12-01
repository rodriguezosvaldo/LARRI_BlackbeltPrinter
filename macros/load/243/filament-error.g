; filament-error.g
; Run by RRF 3.5 (from 0:/sys) instead of its default action (message + pause) when a
; filament monitor reports an error. param.D = extruder, param.P = status code, param.B = board.
; Saves why in global variables, which the ESP32 monitor reads (rr_model key "global") to
; recover automatically from "tooLittleMovement" (printer.cpp checkFilamentRecovery).
if !exists(global.filamentErrorCount)
  global filamentErrorCount = 0
if !exists(global.filamentErrorStatus)
  global filamentErrorStatus = ""
if !exists(global.filamentErrorCode)
  global filamentErrorCode = -1
set global.filamentErrorStatus = sensors.filamentMonitors[param.D].status
set global.filamentErrorCode = param.P
set global.filamentErrorCount = global.filamentErrorCount + 1   ; last: the ESP32 reacts to it
M118 S{"Filament error on extruder " ^ param.D ^ ": " ^ global.filamentErrorStatus ^ " (code " ^ param.P ^ ")"}
M25                   ; pause (runs pause.g); not done by RRF when this file exists
