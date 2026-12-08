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
| `gates` | one segment per distance gate (9 at the radar's default 0.75 m gates), lit by that gate's moving energy plus its static energy | gates are columns, energy is bar height from the bottom |

Controls: `mode`, `max_range_m`, `moving_color` (default warm `#FF5000`),
`static_color` (cool `#0050FF`), `fade` (1 s), `reverse` (near end at the
last pixel), plus the standard `master_brightness` and `rate`. Reports more
than 2 s old count as nobody there, so a lost link fades the lights out
rather than freezing them.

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
To run it as a service see `deploy/README.md` (`ltp-radar-source.service`).

## How it talks to the radar

The LD2410C carries its UART protocol over BLE unchanged: notifications on
characteristic FFF1, commands written to FFF2 (`ble_link.py`). On every
connection the link sends the Bluetooth password (command 0x00A8; the radar
sends nothing until it is unlocked), then enable config, engineering mode on
(0x0062, for the per-gate energies), end config. It then streams reports; if
the radar disconnects, or sends nothing for 5 s, it reconnects with backoff
(1 s doubling to 30 s). The link runs in its own thread with its own asyncio
loop, so a slow scan or connect never stalls the render loop or mDNS.

`ld2410.py` is the byte protocol alone: frame builders, report and ack
parsing, and a parser that reassembles frames split across notifications and
resyncs after junk. Frame layouts were checked against the `ld2410-ble`
0.2.0 library that Home Assistant uses (its command bytes are in the tests).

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
  UDP: capabilities, a control set, a subscription, pixels.

## On the board

Nothing yet. Written and tested on 2026-12-08 in a VM with no Bluetooth
adapter: `--scan` there reports "Bluetooth not available" (bluetoothd not
running) and exits 1, as it should.

## Not verified

- Any of it against a real LD2410C: the handshake, whether this radar's
  firmware acks the password command (the link carries on without an ack and
  only gives up on an explicit refusal), and the report rate over BLE.
- That engineering mode over BLE gives 9 gates at the default settings, and
  what happens to `gates` and `max_range` if the radar is set to 0.2 m gates.
- Picture orientation: which end of a strip should be "at the radar" for a
  given mounting (`--reverse` flips it).
- Whether the radar takes a second connection while the phone app holds one.
- Running as the `ltp` service account (the `bluetooth` group and D-Bus
  policy on the Pi).
