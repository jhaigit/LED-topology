# ltp-radar-source: HLK-LD2410C presence radar over Bluetooth

An LTP *source* that draws what an HLK-LD2410C 24 GHz radar sees. It runs on
any Linux host with a Bluetooth adapter (a Raspberry Pi, a laptop), connects
to the radar over Bluetooth LE with nothing wired to it, and serves a
picture like any other source: the controller finds it by mDNS and routes it
to a sink.

Asked for on 2026-12-08: "Create a source that uses an HLK-LD2410C over
bluetooth."

## What it draws

`--mode`, also a control the controller can change live:

| mode | strip | matrix |
|---|---|---|
| `presence` | everything glows: moving colour while something moves, static colour while someone is there but still; fades out over `fade` s | same on every row |
| `distance` (default) | a range scale, pixel 0 = at the radar, last pixel = `--max-range` (6 m): a blob of the moving colour at the moving target, one of the static colour at the static target, each as bright as the radar's energy for it (never below 25 %, so a weak echo still shows) | same line on every row |
| `gates` | one segment per distance gate (9 at the radar's default 0.75 m gates), lit by how far that gate's moving energy is above the radar's own threshold for it, plus the same for its static energy; an empty room is dark | gates are columns, the level is bar height from the bottom |

Controls: `mode`, `max_range_m`, `moving_color` (default warm `#FF5000`),
`static_color` (cool `#0050FF`), `fade` (1 s), `reverse` (near end at the
last pixel), plus the standard `master_brightness` and `rate`. Reports more
than 2 s old count as nobody there, so a lost link fades the lights out
rather than freezing them.

In `gates` mode a gate's level is 0 at the radar's threshold for that gate
and 1 at energy 100; gates the radar does not use (beyond its farthest
moving or static gate) stay dark. The thresholds are read from the radar on
every connection, so changes made in the HLKRadarTool app are picked up on
the next one. If they cannot be read the raw energies are drawn, and the
background noise of an empty room shows (energies of 0 to 27 were seen with
nobody there).

## Inputs for controller rules

Whatever the mode, the source reports five inputs; the controller hears
them and its rules can fire on them (Rules page, trigger "Input change",
device = the radar source). They are sent only when they change.

| id | name | type | value |
|---|---|---|---|
| 0 | `presence` | motion | true while the radar reports any target. This is the radar's own decision, so it holds through the radar's no-one duration (5 s as set) |
| 1 | `moving` | motion | true while it reports a moving target |
| 2 | `still` | motion | true while it reports a still target |
| 3 | `zone` | zone | `none`, `near`, `middle` or `far`: the radar's detection distance against the `near_m` (1 m) and `far_m` (3 m) controls, with 15 cm of hysteresis at each boundary |
| 4 | `distance` | analog | detection distance in cm, 0 with nobody there; sent at most twice a second and only on a 10 cm change: for display, not triggers |

`zone` and `distance` use the radar's detection distance, which on
2026-12-08 followed a walk smoothly (141 to 280 cm) where the moving
target's distance jumped about (358, 225, 98 cm). Two seconds without a
report count as nobody there, for the inputs as for the drawing.

A light that follows presence is one rule in the controller: an "Input
State" rule on `presence` equals `true`, with the hall route enabled under
"Actions" and disabled under "When it ends". "Stay on after" keeps the light
on for that long after the radar stops reporting anyone (on top of the
radar's own 5 s), "Off if unreachable for" turns it off if this source stops
answering, and "Only during a time window" limits it to the night, by clock
times or from sunset to sunrise. `zone` changes to `near` -> start a
sequence is an "Input Change" rule as before. `distance` can be compared
with above and below, but it is sent at most twice a second and only on a
10 cm change, so use `zone` for triggers where it fits.

## Running it

```bash
pip install -e ".[radar]"                          # bleak
ltp-radar-source --scan                            # find the radar: HLK-LD2410_xxxx, address, RSSI
ltp-radar-source --monitor -a AA:BB:CC:DD:EE:FF    # print its reports, no LEDs
ltp-radar-source -a AA:BB:CC:DD:EE:FF -d 60 -m distance
ltp-radar-source -d 16x16 -m gates                 # first radar found by name
```

Without `--address` it takes the first device advertising a name starting
`HLK-LD2410` (`--name-prefix` to change). `--password` if the radar's
Bluetooth password was changed from the factory `HiLink` in the HLKRadarTool
app. Close that app first: the radar is unlikely to accept two connections.

The source's id, which rules and routes on the controller hold it by, is made
from the radar's address with `--address`, and from the host's name and
`--name` without it. It stays the same over restarts; pinning the radar with
`--address` also keeps it when the host or the source is renamed. Adding or
changing `--address` changes it.

To run it as a service see `deploy/README.md` (`ltp-radar-source.service`).

## How it talks to the radar

The LD2410C carries its UART protocol over BLE unchanged: notifications on
characteristic FFF1, commands written to FFF2 (`ble_link.py`). On every
connection the link sends the Bluetooth password (command 0x00A8; the radar
sends nothing until it is unlocked), then enable config, read parameters
(0x0061, the gate thresholds), engineering mode on (0x0062, for the
per-gate energies), end config. If a radar pinned with `--address` is not
found, the link first asks BlueZ whether it still holds that radar connected
from a process that died without closing the link (a connected radar does not
advertise, so no scan can find it); if so it disconnects it and scans again
at once. A radar found by name is never disconnected this way: it might be
another program's. SIGTERM (how systemd stops the service) closes the link
the same way Ctrl-C does. It then streams reports; if
the radar disconnects, or sends nothing for 5 s, it reconnects with backoff
(1 s doubling to 30 s). The link runs in its own thread with its own asyncio
loop, so a slow scan or connect never stalls the render loop or mDNS.

`ld2410.py` is the byte protocol alone: frame builders, report and ack
parsing, and a parser that reassembles frames split across notifications and
resyncs after junk. Frame layouts were checked against the `ld2410-ble`
0.2.0 library that Home Assistant uses (its command bytes are in the tests);
the read-parameters reply layout against the `ld2410` 1.1.1 PyPI library
(which itself drops gate 8 when slicing the thresholds; this reads N+1).

## Tests

```bash
python -m pytest tests/test_radar_source
```

- `test_ld2410_protocol.py`: command bytes against the reference library;
  reports and an ack written out by hand; byte-at-a-time feeding; resync.
- `test_radar_pattern.py`: each mode under a fake clock, fades, staleness,
  reverse, matrix bars.
- `test_ble_link.py`: the link against a stand-in `bleak` that plays the
  radar: handshake order, reconnect after a drop, wrong password, a silent
  radar, stop during a long scan.
- `test_radar_source_e2e.py`: the real `Source` over its control port and
  UDP: capabilities (inputs included), a control set, a subscription, pixels.
- The inputs: `test_radar_pattern.py` (state, zone hysteresis, distance
  throttling, clearing when reports stop) and, for sources' inputs in
  general, `tests/test_controller/test_source_inputs.py` (a real source, the
  controller's input manager and rule engine, the web pages).

## On the board

2026-12-08, Raspberry Pi "3pi" (`ltp` account, `.venv-3pi`), radar
`HLK-LD2410_7286`, `--monitor` (the firmware before the thresholds were read):

- Found by address, connected, unlocked with the factory password; every
  command acked (no "no ack" warnings). About 3.5 s from "connecting" to
  "streaming".
- One basic report arrives during the handshake, before engineering mode;
  every later one is an engineering report with 9 moving and 9 static gate
  energies (N = 8).
- Reports about 10 a second (0.09 to 0.12 s apart, now and then two 2 ms
  apart, delivered together).
- Walking towards and away from it, the moving distance followed: about
  90 cm out to 300 cm and back in to 30 cm. Static energies saturate (100)
  over gates 2 to 6 with someone in the room.
- Empty room, state `none`: the radar keeps repeating the last distances
  (392 cm) with energy 0; gate energies sit at 0 to 14, one static gate
  decaying from 27. That noise is why `gates` now draws above-threshold
  levels only. Static gates 0 and 1 always read 0.

Same day, after the threshold read was added (`--monitor` again): the
thresholds come back as moving 50 50 40 30 20 15 15 15 15, static
0 0 40 40 30 30 20 20 20, both to gate 8, no-one duration 5 s (the values
in the tests). About 2.2 s from "connecting" to "streaming". In the empty
room every gate energy is below its threshold, so `gates` would be dark;
the closest is static gate 6 at 16 to 18 against 20.

Then on a strip, routed from the controller: the owner, 2026-12-08, "gates
and distance both work on the strip, presence seems to work too."

Earlier, in a VM with no Bluetooth adapter, `--scan` reports "Bluetooth not
available" (bluetoothd not running) and exits 1, as it should.

As a systemd service on 3pi, 2026-12-09: `ltp-radar-source.service` with
`ExecStart` pointed at 3pi's venv (`.venv-3pi`, not `venv/`) and the radar's
address pinned. The owner: "it's running as a service now, connected and
streaming". So the `bluetooth` group and BlueZ's D-Bus policy are enough
under the unit's hardening (`ProtectSystem=full`, `ProtectHome=read-only`).

Same day, the radar's power cut and restored under the service: the link
saw "no report for 5 s", rescanned, got "radar not found" while it was off,
and was streaming again 2 s after the next scan found it (thresholds read
again). The log also showed a 30 s wait before the first rescan. That wait
was built up partly by retries earlier in the log, but it exposed a real bug:
a link that streamed and then ended (silence or disconnect, the only ways
a link ends) counted as a failed attempt, so the reconnect wait never reset
to 1 s. Fixed that day; the log now names the wait ("backoff 1 s after ...").

Then `systemctl restart` with the radar on: the new process never found it.
The old one had died on SIGTERM without closing the link, so BlueZ still
held the radar connected and it had stopped advertising. The owner
confirmed it: "dignosis seems correct and after the bluetoothctl disconnect
it did re-connect." Fixed that day twice over: SIGTERM now closes the link,
and a pinned radar left connected by a dead process is disconnected over
BlueZ's D-Bus before scanning again.

The release, on 3pi the same day: the restart onto that code was still a
SIGTERM to the old code, which left the radar held. The new process logged
"BlueZ still held 77:87:67:C8:72:86 connected ...; disconnected it, scanning
again", found the radar on the next scan 1.4 s later, and streamed 3.3 s
after that. So the `bluetooth` group may call `Device1.Disconnect` under the
service.

Then one more `systemctl restart`, now a SIGTERM to the new code: the old
process logged "SIGTERM: closing the radar link" (11:24:08) and the new one
found the radar with no stale link to release, streaming at 11:24:45. The
owner: "the restart took a while". The journal showed 30.2 s between
"Stopping source" and "Source stopped" in the old process; the new one
streamed 6.5 s after it started. The 30 s were in libltp's
`ControlServer.stop()`: its loop over open connections skipped every second
one (each closed handler removed itself from the list being iterated), and
asyncio's `wait_closed()` waited for the skipped controller connection until
the controller hung up. Fixed the same day for every source and sink. On
3pi with the fix (11:34): "Stopping source" to "Source stopped" in 17 ms,
and the new process streaming 5.0 s after the old one stopped.

## Not verified


- The inputs on the radar and the controller: written after the strip run.
- Any matrix output (`gates` bars, rows repeated): only a strip has been run.
- Long running: days as the service; reconnects after the radar goes out of
  range (tested only against the stand-in radar).
- What happens to `gates` and `max_range` if the radar is set to 0.2 m gates.
- Picture orientation: which end of a strip should be "at the radar" for a
  given mounting (`--reverse` flips it).
- Whether the radar takes a second connection while the phone app holds one.
