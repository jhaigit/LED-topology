# LTP ToF Source - a VL53L5CX distance image as an LTP source on WiFi

Firmware for a Seeed XIAO ESP32-C6 wired to an ST VL53L5CX time-of-flight
sensor. The sensor measures distance in 8 x 8 zones, to about 4 m, up to 15
times a second. The board sends every measurement to its subscribers as an
8 x 8 RGB picture, distance shown as colour, and appears on the network as an
LTP source: a controller finds it by mDNS, shows its controls, and routes it
to sinks like any other source.

It is to the VL53L5CX what `ltp-thermal-source` is to the AMG8833, with one
difference: the board is the source. No computer sits between the sensor and
the network.

Asked for by the owner on 2026-12-03: "Create a source using an XIAO ESP32-C6
and a VL53L5X V2 (on a carrier exposing VIN GND SCL SDA INT LPn)." ST makes
no VL53L5X; the pins named are those of the VL53L5CX, and that is the sensor
this is written for.

**It runs on the board.** The owner, on 2026-12-03: "The sensor is running
now and routing data to "Small Square"." Before that, everything in it except
the sensor library and the ESP32's own WiFi, mDNS and flash had been run on a
PC against a made-up sensor, with the controller's code on the other end (see
[Tests](#tests)). What has been seen on the board is under
[On the board](#on-the-board); what has not, under
[Not verified](#not-verified).

## Parts

- Seeed XIAO ESP32-C6
- VL53L5CX on a carrier with the pins VIN, GND, SCL, SDA, INT, LPn
- six wires

## Circuit

The XIAO seen from above, USB-C at the top:

```
              Seeed XIAO ESP32-C6
             +--------[USB]-------+
    D0 GPIO0 | o                o | 5V
    D1 GPIO1 | o                o | GND ------------------ GND
    D2 GPIO2 | o -- LPn         o | 3V3 ------------------ VIN
   D3 GPIO21 | o -- INT         o | D10
   D4 GPIO22 | o -- SDA         o | D9
   D5 GPIO23 | o -- SCL         o | D8
   D6 GPIO16 | o                o | D7
             +--------------------+
```

| XIAO pin | Carrier pin | What it is |
| --- | --- | --- |
| 3V3 | VIN | supply, 3.3 V |
| GND | GND | ground |
| D5 (GPIO23) | SCL | I2C clock, 400 kHz |
| D4 (GPIO22) | SDA | I2C data |
| D3 (GPIO21) | INT | the sensor pulls it low for a moment as each frame becomes ready |
| D2 (GPIO2) | LPn | high: the sensor's I2C interface is on. Driven by the firmware |

The four signal wires leave the carrier in the order SCL SDA INT LPn and
arrive at D5 D4 D3 D2: four pins in a row, in the same order.

**VIN goes to 3V3, not to 5V.** The ESP32-C6's pins must not see more than
3.3 V, and a carrier may pull SDA, SCL and INT up to whatever is on VIN. Fed
from 3V3, no carrier can put more than 3.3 V on a pin. The sensor itself is
ruined by more than 3.6 V on its supply or on any pin (ST's datasheet
DS13754 rev 13, table 11), so 5 V is also the end of a carrier that has no
regulator. I could not identify the carrier from its description, so I do
not know which regulator it has, if any, or where its pull-ups go; see
[Before the first power-up](#before-the-first-power-up).

What the firmware expects of the carrier:

- Pull-ups on SDA and SCL. If the carrier has none, add 2.2 kΩ from each to 3V3.
- Nothing on INT: the XIAO's own pull-up on D3 is switched on.
- Nothing on LPn: the firmware drives it.

INT and LPn can both be left out. The firmware notices a silent INT and asks
the sensor over I2C instead, at the same frame rate, and `info` says so. If
LPn is not wired the carrier has to pull it high itself, and the build should
say so, so that D2 and D3 are left alone:

```bash
make build EXTRA_FLAGS="-DTOF_INT_PIN=-1 -DTOF_LPN_PIN=-1"
```

Pins, I2C speed and the antenna (`-DUSE_EXTERNAL_ANTENNA=1` for the U.FL
socket) are in `config.h`.

### Before the first power-up

Two checks with a multimeter, because the carrier is an unknown:

1. **Pull-up voltage.** Power the carrier alone: its VIN from the XIAO's 3V3,
   GND to GND, nothing else connected. Measure SDA and SCL against GND. Both
   should read close to 3.3 V (pull-ups present) and neither above it. Near
   0 V on both means there are no pull-ups: add the two resistors.
2. **Supply at the sensor.** A pin called VIN suggests a regulator on the
   carrier, and 3.3 V into a regulator comes out lower. The sensor works from
   2.5 V if the carrier runs it at 2.8 V and from 3.0 V if at 3.3 V (same
   datasheet, table 12). If the sensor is never found (step 4 below), this is
   the first thing to suspect. Feeding VIN from 5V instead is for a carrier
   known to have a regulator, and then only if check 1, repeated with VIN at
   5 V, still shows no more than 3.3 V on SDA, SCL and INT.

While ranging the sensor draws 95 mA typically and 130 mA at most, the sum of
its two supplies, with peaks 20 mA above that (table 14). Seeed publishes no
limit for the XIAO's 3V3 pin that I could find. A supply that sags shows up
as the board restarting; `info` then says
`Last restart: supply voltage dropped`.

## Build and upload

```bash
make setup                      # ESP32 core, ArduinoJson and SparkFun's VL53L5CX library, first time only
make build
make upload PORT=/dev/ttyACM0
make monitor PORT=/dev/ttyACM0  # the USB console
```

Built against Arduino core 3.3.6 for ESP32, ArduinoJson 7.4.2 and SparkFun
VL53L5CX Arduino Library 1.0.3. The sketch takes 1.18 MB of the 1.31 MB the
default partition scheme has for a program (90 %); 84 KB of that is the
sensor's firmware.

If the upload cannot connect, hold the BOOT button while plugging the board
in.

Build with `make`, not from the Arduino IDE, if you can. The Makefile passes
six `VL53L5CX_DISABLE_...` options to the sensor library that switch off the
measurements the sketch does not use. Without them the sketch works the same
but reads 1440 bytes from the sensor per frame instead of 316, which at
400 kHz is some 32 ms instead of 7 (worked out from the sizes, not measured).

## First power-up

With the board on USB and a serial terminal open (`make monitor`):

1. It prints `LTP ToF Source starting...`, its device ID, and, having no
   WiFi yet, `WiFi: No credentials configured. Use: wifi <ssid> <password>`.
   The LED blinks slowly.
2. Within a second: `Sensor: found, sending it its firmware (takes a few
   seconds)...`. The sensor has no firmware of its own; 84 KB go to it over
   I2C at every start. Then `Sensor: started in ... ms` and
   `Sensor: ranging 8x8 at 15 Hz`.
3. `zones` prints what the sensor sees, in millimetres, laid out as the
   picture is. Hold a hand over one edge of the sensor and see which side of
   the table the small numbers are on. If it is not the side you expect, set
   it right now: `set rotation 90` (or 180, 270), `set mirror on`.
4. If instead it prints `Sensor: no answer at I2C address 0x29`: the sensor
   did not acknowledge. Check the six wires, the two meter readings above,
   and that LPn really is on D2. The firmware goes on looking every two
   seconds, so a wire can be moved with the board running.
5. `info` shows how frames are found: `Frames: 150 (150 by INT, 0 by
   polling), 15 per second` is all six wires working. All of them by polling,
   and the line `INT has not been seen: check the wire to D3`, means the INT
   wire is not doing its work; the pictures are the same either way.
6. `wifi <ssid> <password>`, then `reboot`. It connects, prints its IP
   address, and the LED goes steady.

## Using it

Once on WiFi the device advertises `_ltp-source._tcp` and turns up among the
controller's sources under its name, `VL53L5CX ToF` unless changed with
`name <new name>`. Route it to a sink as any other source. Its picture is
8 x 8, so an 8 x 8 matrix shows it zone for zone; the controller scales it to
anything else.

Give each device a name of its own if there are several: the mDNS host name
is made from it (`VL53L5CX ToF` is `vl53l5cx-tof.local`) at the next reboot.

### Controls

| Control | Values | Default | What it does |
| --- | --- | --- | --- |
| `palette` | ironbow, heat, grayscale, arctic, rainbow | ironbow | Colours that distance is shown in. The first four are the thermal source's, stop for stop |
| `auto_range` | on/off | on | Fit the colours to the nearest and farthest thing in view |
| `range_min` | 0 to 4000 mm | 0 | Distance shown as nearest when `auto_range` is off |
| `range_max` | 0 to 4000 mm | 2000 | Distance shown as farthest when `auto_range` is off |
| `invert` | on/off | off | Far is the bright end of the palette instead of near |
| `master_brightness` | 0 to 1 | 1 | Scales every pixel |
| `rotation` | 0, 90, 180, 270 | 0 | Turn the picture clockwise |
| `mirror` | on/off | off | Flip the picture left to right, after turning it |
| `resolution` | 8x8, 4x4 | 8x8 | Zones the sensor ranges. The picture stays 8 x 8: at 4x4 each zone fills four pixels |
| `rate` | 1 to 15 Hz at 8x8, 1 to 60 Hz at 4x4 | 15 | Ranging frames per second, each sent as one picture |
| `sharpener` | 0 to 99 % | 14 | How hard the sensor separates neighbouring zones at an edge. 14 is the sensor's own default |
| `target_order` | closest, strongest | strongest | Which target a zone reports when it sees more than one |
| `sensor_status` | read-only | | What the sensor is doing, or what is wrong with it |

Changes made over the network or with `set` are written to flash three
seconds after the last of them, so a slider being dragged costs one write.
`reset` puts the picture and sensor controls back to these defaults and keeps
the name and WiFi.

### The picture

- **Near is bright** unless `invert` is on. A zone in which the sensor found
  no target it trusts (ST's target status other than 5 or 9) is drawn as far
  away.
- **Auto range** follows the nearest and farthest valid zone. A limit moves
  outward at once and comes back in slowly (a time constant of about 8.5 s at
  15 Hz), so the colours of a scene do not pump when something passes through
  it. The two limits are never less than 100 mm apart: a flat wall is one
  colour, not its own noise spread over the palette.
- **Which way up** depends on how the carrier is mounted. With `rotation` 0
  the picture is the one SparkFun's example prints "to reflect reality": the
  sensor's rows from the top, each read right to left. Step 3 above is how to
  find the right setting.

### Status LED

| LED | Meaning |
| --- | --- |
| steady | on WiFi, frames coming from the sensor |
| slow blink, 1 s | no WiFi |
| fast blink, 0.2 s | on WiFi, no frames from the sensor |

### Console commands

`wifi <ssid> <password>`, `name <device name>`, `info`, `zones`, `controls`,
`get <control>`, `set <control> <value>`, `save`, `reset`, `reboot`, `help`.

## How it behaves

- **Streams.** A subscriber names the address and UDP port its frames are to
  go to; up to six at once, eight control connections. A stream belongs to
  the control connection that asked for it and ends when that connection
  closes, so a controller that crashes does not leave frames going nowhere.
  A peer that vanished without closing (power cut, cable pulled) is found by
  TCP keep-alive within about 25 s.
- **After a restart there are no subscribers.** The board keeps no list of
  them over a restart; whoever wants its frames has to subscribe again. It is
  back on the network within seconds and says no goodbye first, so discovery
  never shows it as gone. The controller notices by the control connection it
  subscribed on, which it keeps alive (`libltp.transport`: a probe after 5 s
  of silence), and makes the route again: a few seconds after the board is
  back. A controller from before 2026-12-03 does not, and shows the route as
  active with nothing arriving until the route is disabled and enabled.
- **Why it restarted.** `info` and the first lines after a start say
  `Last restart:` with the cause in words, the core's number for it and the
  chip's own code (`soc/reset_reasons.h` in the ESP32 core), for the causes
  the words do not tell apart.
- **No frames, no pictures.** The device sends a picture for each frame the
  sensor delivers and nothing otherwise. With the sensor missing, a
  controller's route shows its "No data received" warning and `sensor_status`
  says why.
- **Sensor trouble.** A sensor that is absent is looked for every 2 s. One
  that fails to start is tried again every 5 s. One that stops delivering
  frames for 4 s is started from scratch. In all three cases the device stays
  on the network.
- **While the sensor starts**, a few seconds at power-up and after trouble,
  the control channel does not answer: the library's start does not return
  until the sensor has its firmware. Requests wait and are answered after.
- **Watchdog.** SparkFun's library (ST's driver, in the version it carries)
  waits for the sensor in loops with no way out, so a sensor that answers its
  address but not the question, or a wire that comes off mid-start, would
  hold the board for good. The loop therefore runs under a 30 s watchdog that
  restarts the board. After such a restart the sensor is left alone for 60 s:
  the device is reachable meanwhile, and `info` and `sensor_status` say what
  happened.
- **No device auth.** As with the Python sources, anyone on the network can
  subscribe and set controls.
- **IPv4 only** for where frames are sent.

## Files

| File | What is in it |
| --- | --- |
| `config.h` | the circuit, pins, every limit and timing |
| `tof_sensor.h` | finding, starting and reading the VL53L5CX; what to do when it goes wrong |
| `tof_image.h` | from a ranging frame to an 8 x 8 RGB picture: orientation, range, palettes |
| `tof_settings.h` | the settings, the control table, and the one place values are checked |
| `source_protocol.h` | the control channel: capability, subscribe, stream control, controls |
| `ltp_packet.h` | the UDP data packet |
| `net_transport.h` | WiFi, the TCP control connections, mDNS, UDP |
| `usb_terminal.h`, `console.h` | the USB console |
| `ltp_tof_source.ino` | settings storage, console commands, watchdog, the loop |

## Tests

`tests/test_firmware/test_tof_source.py` compiles this sketch, unchanged, for
the PC and runs it. WiFi becomes loopback sockets, flash a file, and the
sensor library is replaced by a made-up sensor that ranges whatever scene a
test sets and can be told to be absent, fail to start, stall, lose its INT
wire or hang. The tests then use the device as a controller does, through
`libltp`, and one of them through the controller's own `Controller` and
`RoutingEngine`, from the discovery record to frames arriving at a sink.

```bash
venv/bin/python -m pytest tests/test_firmware/test_tof_source.py
```

They cover start-up and pin use, the advertisement, every control-channel
message and its refusals, streams and when they end, the picture (every
rotation and mirror, 4 x 4, the palettes against `ltp_thermal_source`'s own,
range, invalid zones), each kind of sensor trouble, the watchdog, WiFi loss,
connection limits, the console, stored settings including damaged ones, and
`millis()` wrapping round.

## On the board

2026-12-03, the owner: "The sensor is running now and routing data to "Small
Square"." The same day, `info` at the USB console, 319 s after a restart
asked for with `reboot` (network names and addresses left out):

```
Last restart: reboot asked for
Signal: -44 dBm
Control Port: 5000 (TCP), 1 connection(s) open
Status: ranging 8x8 at 15 Hz
Frames: 4798 (4798 by INT, 0 by polling), 15 per second
Read errors: 0  Stalls: 0  Starts: 1
Packets: 3116 sent, 0 failed
Free heap: 288576 bytes
```

What that shows:

- The sensor starts over the ESP32-C6's I2C and ranges at 8 x 8, 15 Hz, with
  every frame read and none in error, for five minutes.
- INT works: every frame was announced by it, none found by polling.
- WiFi joins with the name and password read from flash at the start (the
  `wifi` command only stores them), and the restart's cause is reported.
- A controller subscribes and is sent every frame: one stream, no packet
  refused by the network.

Later the same day the picture at the sink had stopped while the controller
still showed the route as active. `info` on the board:

```
Uptime: 5946 sec
Last restart: other
Control Port: 5000 (TCP), 0 connection(s) open
Frames: 90113 (90113 by INT, 0 by polling), 15 per second
Read errors: 0  Stalls: 0  Starts: 1
Packets: 0 sent, 0 failed
No subscribers
```

What that shows:

- The board had restarted with nobody watching, 99 minutes before, and has
  ranged without an error since.
- The controller had not subscribed again: nothing told it the board had
  been away. Fixed in the controller (see [How it behaves](#how-it-behaves));
  `tests/test_controller/test_route_source_restart.py` and
  `test_a_route_gets_its_picture_back_after_the_board_restarts` hold it.
- Why the board restarted is not known. "other" was all the firmware said
  for six causes. By the core's own table (read from its
  `esp_reset_reason_init`, core 3.3.6) it was not power-on, the reset over
  USB, a brown-out, a crash that reported itself, or the loop's watchdog:
  each of those has its own words. What is left is the interrupt watchdog,
  one of the chip's own watchdogs (RTC, super), or a cause the core does not
  identify. The firmware now names the first two and prints the chip's code
  with every cause, so the next one can be told.

Later still, with the board on the new firmware and the controller on the new
code, the owner typed `reboot` at the console while the route was active:
"seems to work, data after reboot". From the console (the network's name, the
device's id and the addresses left out):

```
Rebooting...
rst:0xc (SW_CPU),boot:0x7f (SPI_FAST_FLASH_BOOT)
Last restart: reboot asked for (reason 3, chip code 0x0C)
Sensor: started in 2698 ms
Sensor: ranging 8x8 at 15 Hz
mDNS: Started as vl53l5cx-tof.local, service _ltp-source._tcp
WiFi: Client 0 connected from <controller> (1 open)
WiFi: Client 0 disconnected
WiFi: Client 0 connected from <controller> (1 open)
WiFi: Client 1 connected from <controller> (2 open)
WiFi: Client 1 disconnected
```

What that shows:

- The route comes back by itself. Once the board is on the network again the
  controller opens a control connection and keeps it, and the picture is
  back at the sink. The two connections that open and close fit the
  controller reading the device's capabilities and controls, which it does
  on a connection of its own for any source it finds (`_fetch_device_info`);
  the console does not say what a connection was used for. How long the
  picture was away was not timed.
- The cause of a restart is printed in its new form on the board. The chip's
  code in it is the one the chip's ROM prints itself (`rst:0xc`), and the
  line is the one the PC test expects for this cause.
- The sensor took 2.7 s to start.

## Not verified

- **Why it restarted on 2026-12-03**, as above, and whether it will again.

- **The carrier.** Which one it is, and what its regulator and pull-ups are.
  The supply at the sensor has not been measured; that it ranges shows the
  supply is enough to run, not that it is inside ST's limits. INT working
  says nothing of a pull-up on the carrier: the firmware turns on the
  ESP32's own.
- **Sensor timing.** How long a frame read takes on the board. A start took
  2698 ms the one time it was noted (2026-12-03).
- **Which way up the picture is.** The default follows SparkFun's example.
- **4 x 4, and 60 Hz.** Whether the loop keeps up with reads, WiFi and
  several subscribers at that rate has only been run on the PC.
- **What happens when things go wrong.** The sensor unplugged or stalled, the
  30 s watchdog, WiFi lost and found again, a controller that goes away
  without closing: all run on the PC only.
- **The other settings kept over a restart.** Only the WiFi name and password
  are known to have come back from flash.
- **The status LED's polarity.** Taken from Seeed's documentation as lit when
  low; if it is the other way round, swap `STATUS_LED_ON` and `STATUS_LED_OFF`
  in `config.h`.
- **Power.** Nothing has been measured.
