# LTP Development TODO

## Known Issues

### ESP32 Ring Hang - Power Related

**Status**: Resolved

The ESP32 ring controller experienced intermittent hangs (LED freeze, WiFi
unresponsive) under high brightness. Root cause was electrical — 202 APA102
LEDs at full brightness draw ~12A, causing voltage sag/brownout.

**See**: `arduino/ltp_esp32_ring/HANG_INVESTIGATION.md` for full analysis.

---

### Control Set Flakiness

**Status**: Mostly resolved, low priority

The ~50% failure rate for control sets via the web UI has been largely fixed
through communication and connection pool improvements. A remaining edge case
exists where commands sent in rapid succession can cause one to be lost, but
this needs more testing to confirm. Low priority.

**See**: `docs/control-set-failure-diagnosis.md` for original analysis.

---

### Serial Sink Reconnect Failure

**Status**: DONE

The serial sink (v2_renderer) failed to reconnect after a communication error
because error paths set `_connected = False` without closing the old LtpDevice.
The orphaned reader thread held the serial port open and consumed incoming
bytes, preventing all future reconnects.

**Fix**: Added `_close_device()` helper that properly stops the reader thread
and closes the serial port. Called from all error paths and before creating a
new device in `open()`.

### Level Rule Does Not Re-send Its Actions

**Status**: Open. Fix proposed 2026-12-22; owner: note it, do not address it
for now.

**Symptoms**: Presence is detected and the rule reads "on", but the light is
off, and stays off until the rule next turns off and on again.

**Seen**: 2026-12-22 on `block`, after restarting the services. The rule
"office presence" turned on within 50 ms of Office Lights (a Nano on `3pi`)
being discovered; the controller recorded the fill as sent, the light stayed
off.

**Cause**: A level rule runs its actions only when it turns on or off, and a
fill or clear is one UDP packet that nobody confirms. If the packet is lost,
or the device restarts afterwards (fleet restart, power cut, USB replug),
nothing sends it again. Which of these it was on 2026-12-22 was not
established; a restart of the fleet on `3pi` after the rule fired is the
guess.

**Proposed fix**: When a sink comes back (its connection or its serial device
reconnects), send again the last fill or clear of the level rules that act on
it; and send it once more a few seconds after the controller starts.

**To decide first**: A light changed by hand in the meantime would go back to
what the rule says when it reconnects.

**Workaround**: Disable the rule and enable it again. When updating, restart
the sink hosts first and the controller last.

**Related**: §11.3 and §11.6 of
`docs/proposals/rule-engine-state-and-timing-plan.md`.

### Intermittent Simulator Test: Info Request Unanswered

**Status**: Open, not looked into. Noted 2026-12-22.

**Symptoms**: `test_cli_library_drives_the_firmware` in
`tests/test_firmware/test_stream_serial_sim.py` fails now and then, also when
run alone: 4 of 10 runs and 5 of 16 on 2026-12-22, the 16 with the source of
commit `2a5353b`. In the failure looked at, the simulated 328P did not
answer `refresh_info()` within the 1 s timeout (`Timeout waiting for response
0x20`), right after `num_pixels` was set to 144 and read back.

**To find out**: Whether it is the test (the simulator running slower than
the timeout allows) or the firmware or library losing a request. If the
latter, a real 328P could miss an info request after its pixel count changes;
the serial sink asks for the info at every stream setup and closes the serial
connection when no answer comes.

---

## Protocol & UI Cleanup

All 6 protocol cleanup items are complete.

### 1. Build Information Display — DONE
### 2. Control Classification (Low-Level vs High-Level) — DONE

- [ ] UI can filter/group controls by category (low priority)

### 3. Action-Type Controls — DONE
### 4. Control Descriptions and Units — DONE
### 5. Robust Signal Handling for mDNS Cleanup — DONE
### 6. mDNS Discovery IPv4/IPv6 Fixes — DONE

---

## Sequences & Scheduled Automation

### Sequences and Timed Execution

**Status**: DONE

Ordered lists of actions with delay and random jitter between steps.
Supports loop mode and start/stop/pause/resume lifecycle. Full CRUD API
and dashboard UI with step editor modal.

### Schedule Triggers for Rules

**Status**: DONE

Rules can now use cron-based time triggers with a time picker UI,
day-of-week checkboxes, and optional jitter. Rules can trigger
Start/Stop Sequence actions.

### Rule State, Timing and Time Windows

**Status**: Implemented 2026-12-10, tested in software; not yet run on
hardware and not yet on `block`

Rules that are on while a condition holds (`input_state` with `for_s`,
`hold_s`, `release`, `stale_s`, `exit_actions`), above/below comparisons,
`cooldown_s`, time windows (`during`, the `time_window` trigger) with clock
times or sunrise/sunset, schedule repairs, and an admin Settings page that
holds the controller's location.

**See**: `docs/proposals/rule-engine-state-and-timing-plan.md`; its §11 is
the record of what was built, what differs from the plan's wording and what
is left.

Left to do:

- The hardware checks of the plan's §8 (presence light, only at night, a
  radar power cut), with the owner present.
- Before it goes to `block`: look at its `controller.yaml` for
  `input_state` rules, which now fire once per period of the condition
  holding, not on every matching event.
- The sink path on reconnect (plan Phase 5, item 2): not done; findings in
  the plan's §11.

### Sequence UI Improvements

**Status**: DONE

- Sink/source/route/sequence targets use dropdowns instead of typed names
- Fill Solid uses a color picker instead of typed hex
- Set Control shows a dropdown of available controls fetched from the sink
- Enum controls (e.g. local_mode) show labeled option dropdowns
- Boolean/number controls get appropriate input types
- Delay and jitter fields show placeholder text when empty

---

## Future Considerations

### Unify Rule and Sequence Action Sets

Rules and sequences should support the same set of actions wherever that
makes sense. Currently some action types are only available in one context.

### Absolute Wall-Clock Times in Sequences

Sequence steps currently only support relative delays from the previous step.
If the schedule trigger + sequence combination proves inadequate for certain
use cases, consider adding support for absolute wall-clock times within
sequence steps.

---

## Notes

- Protocol changes should maintain backward compatibility where possible
  (description can be optional, flags default to 0)
- ESP32 JSON protocol may differ from serial binary protocol - document
  which features apply to which
- Test with both serial sinks and ESP32 ring after changes
