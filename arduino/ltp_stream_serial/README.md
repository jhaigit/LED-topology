# LTP Stream (serial) - pattern-only LED controller

Firmware for an Arduino Uno / Nano (ATmega328P), a Teensy 3.2 or a Teensy 4.0
that speaks LTP serial protocol v2 but takes no pixel data. The device shows its own
patterns, chosen and tuned through controls. Every pixel is calculated while
the frame is being sent, so there is no frame buffer and the pixel count is
not limited by RAM: the same 2 KB Nano that holds 80 pixels in
`ltp_328p_dual` drives 1000 here.

This is a special variant of the LTP firmware, not a replacement for any of
it: the other sketches under `arduino/` take pixel data and are what a device
runs unless it is to have more LEDs than its RAM holds, or to show patterns
with no host sending frames. Those sketches get no no-buffer mode: working
without a buffer stays in special variants like this one, each a sketch of
its own (owner, 2026-12-02; checked by
`tests/test_firmware/test_special_variants.py`).

The Teensy 4.0 build can also work the ordinary way, with a frame buffer, and
then takes pixel data as well: its `frame_buffer` control switches between
the two. See [Stream or frame buffer](#stream-or-frame-buffer-teensy-40).

Patterns and controls are listed in
[libraries/LtpStreamFx/README.md](../libraries/LtpStreamFx/README.md). Every
board has the twelve base patterns; the Teensy 4.0 has six more (Fireworks,
Bounce, Meteors, Lava Lamp, Aurora, Raindrops) that need its speed.
The ESP32 version, on WiFi, is `ltp_stream_esp32`.

## Hardware

| | ATmega328P (Uno, Nano) | Teensy 3.2 | Teensy 4.0 |
| --- | --- | --- | --- |
| Host link | UART, 115200 baud | USB serial | USB serial |
| WS2812 data | D8 | pin 2 | pin 14 |
| APA102 / SK9822 | D3 data, D2 clock (bit-banged) | 11 data, 13 clock (SPI, 4 MHz) | 11 data, 13 clock (SPI, 4 MHz) |
| LPD8806 | not supported | 11 data, 13 clock (SPI, 2 MHz) | 11 data, 13 clock (SPI, 2 MHz) |
| Factory settings | strip of 60 | strip of 60 | 16 x 16 matrix, serpentine |
| Largest `num_pixels` | 1000 | 4000 | 4000 |
| WS2812 frame time | 102 us per pixel | 30 us per pixel plus the calculation | 30 us per pixel |
| Patterns | 12 | 12 | 18 |
| Frame buffer as an option | no | no | yes: WS2812, up to 256 pixels |
| Heartbeat LED | D13, the built-in LED | none | none |
| Status display | none | none | optional: a 16 x 2 serial LCD on pin 1 |
| Settings | EEPROM, address 128 | EEPROM, address 128 | EEPROM (emulated in flash), address 128 |

The 328P wiring is that of `ltp_328p_dual`, and the settings live at a
different EEPROM address, so a board can be reflashed between the two
firmwares without rewiring or losing either set of settings. Pins and limits
are in `config.h`.

On the Teensy 4.0 the WS2812 data comes from a UART, so it must be a UART
transmit pin: 1, 8, 14, 17 or 20, chosen by `WS2812_PIN_NUMBER` in
`config.h`. Pin 2, which the Teensy 3.2 build uses, is not a UART pin on the
4.0. A WS2812 on 5 V may not read the 3.3 V signal of a Teensy reliably; the
Teensy 4.0 build is set up for the circuit in the next section, which lifts
it to 5 V. An OctoWS2811 adaptor board does the same: pin 14 is its strip 2.

Only one output is active at a time, selected by the `led_type` control.

### Heartbeat LED

**ATmega328P:** the built-in LED on D13 changes state every 0.5 s, so it
blinks once a second. D13 is free because the 328P build bit-bangs its
clocked LEDs on D3 and D2 and does not use SPI. The pin and the interval are
`HEARTBEAT_PIN` and `HEARTBEAT_INTERVAL_MS` in `config.h`; without
`HEARTBEAT_PIN` the code is left out.

What it shows is that the main loop is running, and nothing more: it blinks
the same with no strip connected, with no host, and while frames are being
cut short. An LED that stays on or stays off means the firmware has hung or
the board has no power. The state changes between frames, never
inside one, so it costs the WS2812 timing nothing; with a long strip a
change can come up to one frame late (0.1 s at 1000 WS2812 pixels). No test
watches the pin.

**Teensy 3.2 and 4.0: none.** Their built-in LED is on pin 13, which is also
the SPI clock for APA102 and LPD8806, and the firmware starts SPI at
power-up whatever `led_type` is set, so the pin is never free. Toggling it
with a clocked strip connected would clock rubbish into the strip. Until
one of the following is built, an answer to
`python -m ltp_serial_cli /dev/ttyACM0 info` is the sign of life.
On a Teensy 4.0 with the status display, the display is one too: its second
line changes every 4 s, from `loop()`. Text that stands still is not: the
display keeps the last it was sent when the firmware hangs.

Two ways to add one, neither built (looked at 2026-12-09):

| | How | Gives | Costs |
| --- | --- | --- | --- |
| Share pin 13 | Start SPI only when `led_type` is a clocked type, and blink pin 13 while it is WS2812; hand the pin over when `led_type` changes | A heartbeat on the built-in LED for WS2812, which is what the 16 x 16 matrix below is | None for APA102 and LPD8806. The hand-over of the pin is new code, to be tried on the board |
| A pin of its own | Define `HEARTBEAT_PIN` as any free pin and have `platformInit()` set it as an output; the code in `loop()` is already shared by all boards | A heartbeat with every LED type | An external LED and resistor |

The heartbeat could also say more than "running", as the status LED of
`ltp_esp32_ring` does with its blink rate: a different rate while a host is
talking to the device, or while frames are being cut. Not built either.

## Teensy 4.0 with a 16 x 16 WS2812 matrix

The hardware the Teensy 4.0 build is set up for. One gate of a 74AHCT125
lifts the data signal to 5 V for a 16 x 16 panel of WS2812B, 256 LEDs wired
as one chain. The schematic is drawn in the Teensy 4.0 section of `config.h`,
with what each part is for. Built on 2026-12-02 and reported good that day:
the panel shows the patterns (see Teensy 4.0 under "How the frame is sent").

### Parts

| | Part | For |
| --- | --- | --- |
| U1 | 74AHCT125. A 74HCT125 also works; a 74AHC125 or 74HC125 does not | lifts the 3.3 V data signal to 5 V |
| R1 | 10 kΩ | holds the data line low while the Teensy pin is not driven |
| R2 | 100 Ω; up to 330 Ω will do | damps ringing on the wire to the panel |
| C1 | 100 nF ceramic | supply bypass for U1 |
| C2 | 1000 µF electrolytic, 10 V or more | reservoir where power enters the panel |
| | 5 V supply | see Power |

### Connections

| From | To |
| --- | --- |
| Teensy pin 14 | U1 pin 2 (1A); R1 from there to GND |
| U1 pin 3 (1Y) | R2, then the panel's DIN |
| U1 pin 1 (1OE) | GND |
| U1 pin 14 (VCC) | +5 V of the supply; C1 from pin 14 to pin 7, at the chip |
| U1 pin 7 (GND) | GND |
| U1 pins 4, 5, 9, 10, 12, 13 (inputs of the unused gates) | GND |
| U1 pins 6, 8, 11 (outputs of the unused gates) | not connected |

With the [status display](#status-display) fitted, gate 2 (pins 4, 5, 6) is
no longer unused: its connections are in that section.
| Panel 5V and GND | the supply; C2 across them |
| Teensy GND | GND of the supply |
| Teensy VIN | not connected while USB powers the Teensy |

Fit R2 at U1 and keep the wire from there to the panel short, with its ground
alongside: the shortest pulse on it lasts 0.25 us. The wire from the Teensy
to U1 matters less.

Nothing on the 5 V side leads back to a Teensy pin. Teensy 4.0 pins do not
tolerate 5 V.

### Power

U1 runs from the panel's supply, so that it never drives the DIN of a panel
that has no power. The Teensy is powered either

- by USB, with VIN left open and only the grounds joined, or
- by the 5 V supply through VIN. Then cut the VUSB-VIN pads on the underside
  of the Teensy before USB is plugged in as well; otherwise the supply and
  the computer feed each other.

What the panel draws, in amperes, for each pattern at its default settings:

| Pattern | Brightness 64 (default): average | peak | Brightness 255: average | peak |
| --- | --- | --- | --- | --- |
| Off | 0.3 | 0.3 | 0.3 | 0.3 |
| Scanner | 0.6 | 0.8 | 1.4 | 2.2 |
| Rainbow (the default pattern) | 1.9 | 2.0 | 7.0 | 7.2 |
| Fire | 0.7 | 1.1 | 2.0 | 3.7 |
| Sparkle | 0.3 | 0.4 | 0.5 | 0.8 |
| Chase | 0.5 | 0.8 | 1.4 | 2.3 |
| Solid, default colour | 1.5 | 1.5 | 5.4 | 5.4 |
| Comet | 0.5 | 0.5 | 1.3 | 1.3 |
| Waves | 1.2 | 2.8 | 3.9 | 10.5 |
| Twinkle | 0.4 | 0.4 | 0.7 | 0.9 |
| Noise | 1.1 | 2.5 | 3.5 | 9.3 |
| Plasma | 1.9 | 2.2 | 6.9 | 8.1 |
| Ripple | 1.3 | 3.1 | 4.4 | 11.5 |
| Fireworks | 0.3 | 0.6 | 0.6 | 1.7 |
| Bounce | 0.7 | 0.7 | 1.8 | 2.0 |
| Meteors | 0.3 | 0.4 | 0.5 | 1.0 |
| Lava Lamp | 0.9 | 1.0 | 2.9 | 3.3 |
| Aurora | 0.4 | 0.7 | 1.0 | 2.0 |
| Raindrops | 0.9 | 1.9 | 2.7 | 6.8 |
| Solid white (`saturation` 0) | 4.1 | 4.1 | 15.6 | 15.6 |

These are calculated, not measured: 30 s of each pattern rendered by the host
build of the engine, taking 20 mA per colour at full level and 1 mA per LED
when dark. Many WS2812B draw less than 20 mA per colour. Other settings
change the figures; white is the ceiling at any brightness.

The supply on the bench is a lab supply limited to 5 A ("A lab power supply
is being used at 5A max", 2026-12-02). By the figures above:

| `brightness` up to | stays under 5 A |
| --- | --- |
| 78 | white, and so anything at any setting |
| 108 | every pattern at its default settings |
| 118, 133, 155, 174, 185, 236 | Waves, Noise, Plasma, Rainbow, Raindrops, Solid in the default colour |
| 255 | the other eleven patterns, which never reach 5 A |

Past its limit the supply holds the current and lets the voltage fall: the
LEDs dim, turn towards red and may flicker. That looks like a fault in the
data signal, so look at the supply's limit indicator first. Nothing is
damaged. The firmware does not limit the current.

The supply's own ammeter checks the table. With the panel dark, then
`local_mode Solid` at brightness 64, then the same with `saturation 0`, the
table expects 0.26 A, 1.54 A and 4.11 A; whatever the panel really draws for
white, in place of the 4.11, scales the brightness limits above.

With a larger supply, at full brightness the patterns reach 12 A and white
16 A: check what the panel's own wiring and its connector are rated for
before going there.

### Which way up

The factory settings take the first LED to be at the top left with the chain
running right from it, and each row wired in the opposite direction to the
one before: `matrix_width` 16, `matrix_layout` Serpentine. Fire, Fireworks,
Bounce, Meteors and Aurora have an up and a down, so for another mounting
set `matrix_layout`:

| First LED | The chain first runs | `matrix_layout` |
| --- | --- | --- |
| top left | right | 1, Serpentine |
| top left | down | 3, Vert+Serp |
| bottom left | right | 5, Bottom+Serp |
| bottom left | up | 7, Bottom+V+S |

With the first LED on the right the picture is mirrored left to right.

### First power-up

1. Without the panel: `make upload-teensy40`, then
   `python -m ltp_serial_cli /dev/ttyACM0 info`. It should report 256 pixels
   as 16 x 16, and a `load` under 100.
2. Set `brightness 0`, connect the panel and switch on its supply with the
   current limit at 0.5 A. The dark panel should draw about 0.3 A or less; a
   supply that goes into its limit here has a wiring fault to find. Then
   raise the limit to 5 A and set `brightness 64`: diagonal rainbow bands,
   about 2 A.
3. If flames in `local_mode Fire` do not rise from the bottom, set
   `matrix_layout` from the table above, then `control save`.
4. If the panel stays dark, flickers or shows something else, tell the
   circuit from the firmware by switching to the frame buffer:

   ```bash
   python -m ltp_serial_cli /dev/ttyACM0 control frame_buffer on
   ```

   The same pattern is now sent by PJRC's WS2812Serial library, which is
   proven on hardware, on the same pin with the same bit timing. Only where
   the bits come from differs.

   | `frame_buffer` on | `frame_buffer` off | The fault is in |
   | --- | --- | --- |
   | pattern | pattern | nothing |
   | pattern | dark or wrong | this firmware's stream driver. The circuit is good |
   | dark or wrong | dark or wrong | the circuit or the panel, see below |

   With it on, the panel can also be lit from the host, which shows more
   than a pattern does. Each of these is about 1.5 A at brightness 64:

   ```bash
   python -m ltp_serial_cli /dev/ttyACM0 fill 255 0 0    # red: every LED, or note which are not
   python -m ltp_serial_cli /dev/ttyACM0 fill 0 255 0    # green. Red here: set color_order
   python -m ltp_serial_cli /dev/ttyACM0 fill 0 0 255    # blue
   python -m ltp_serial_cli /dev/ttyACM0 control local_mode Rainbow   # back to the patterns
   ```

   If neither mode lights the panel:
   - the panel has power, and the supply's ground is connected and joined
     to the Teensy's (a disconnected supply ground was the fault in the
     first test of this circuit);
   - the data goes into the panel's DIN end, not DOUT (arrows printed on a
     panel point from DIN towards DOUT);
   - 74AHCT125 pin 14 is at 5 V and pin 7 at ground; pin 1 (1OE) is at
     ground - left open, the gate may be off; pin 2 comes from Teensy
     pin 14 and pin 3 goes through R2 to DIN;
   - a meter on DC volts shows the signal as an average. With
     `brightness 0` every bit sent is a 0, high for a fifth of its time,
     and at 60 frames a second the line is busy about half the time: I
     calculate about 0.3 V at Teensy pin 14 and about 0.5 V at 74AHCT125
     pin 3 (not measured). 0 V at pin 14 is no signal from the Teensy; the
     voltage at pin 14 but not at pin 3 is the buffer.

### Status display

Optional, and the Teensy 4.0 build's alone: a 16 x 2 character LCD on a
SparkFun SerLCD v2.5 serial backpack (three wires: 5V, GND, RX) that shows
what the controller is doing. Added 2026-12-10, firmware 1.2. **Working on
the board since 2026-12-11** (owner: "LCD is working"); at first it showed
its splash screen and then stayed blank. The firmware side is also tested on
the host (see [Tests](#tests)). The wiring below is as designed; how it was
built, and what cleared the blank screen, is not recorded here.

The display in hand (owner, 2026-12-10): no version printed on it, "12-4-09" on
the back, a PIC on the board, and a splash screen at power-up that says 2.5.
So it is the SerLCD v2.5 this was written for, and its splash screen is
switched on.

Which build a board runs: `python -m ltp_serial_cli /dev/ttyACM0 info`
gives `Firmware: ltp-stream+LCD` under "Build" when the display code is
built in, `ltp-stream` when it is not (added 2026-12-11). It says what the
firmware is built to drive, not whether a display is fitted: the display is
never read.

What it shows:

| Line | Shows | Examples |
| --- | --- | --- |
| 1 | The pattern on show (`local_mode`), with `cycle` at the right while cycle mode steps through the patterns. `Host pixels` while the LEDs show pixels the host sent (`frame_buffer` on) | `Rainbow`<br>`Fireworks  cycle`<br>`Host pixels` |
| 2, for 4 s | The LEDs the controller is set up for. A matrix as columns x rows, then how it is wired: `S` serpentine, `V` along columns, `B` first LED in the bottom row. A strip as its count. Then the chip, or its first letters where the name does not fit | `16x16 S   WS2812`<br>`60 px     APA102`<br>`16x16 SVB    LPD` |
| 2, for the next 4 s | Frames per second, and beside it: `load`, the share of each pixel's time on the wire that went into calculating it (the `load` control; WS2812 with `frame_buffer` off), or `buffer` with `frame_buffer` on. Once a frame has been cut short, `cut` and how many since power-up, from then on | `62 fps  load 21%`<br>`62 fps    buffer`<br>`62 fps 21% cut 3` |

A change of pattern or of the LEDs shows within a quarter of a second.

**Wiring.** The display's data goes through gate 2 of U1, which was unused:

| From | To |
| --- | --- |
| Teensy pin 1 (TX1) | U1 pin 5 (2A). **Take pin 5 off GND first**: as built, it is tied there with the other unused inputs |
| R3, 10 kΩ | from U1 pin 5 to the Teensy's 3.3 V pin |
| U1 pin 4 (2OE) | GND, where it is already |
| U1 pin 6 (2Y) | the display's RX |
| Display 5V and GND | the 5 V supply |
| Teensy pin 0 | nothing: it is the receive pin of the same UART, and is not used |

- The buffer, because the display runs on 5 V and its data sheet asks for
  "TTL level" on RX without giving a figure. Behind the buffer the question
  of whether the Teensy's 3.3 V is enough does not arise.
- R3 holds the buffer's input high, which is how a serial line rests, while
  the Teensy is not driving pin 1: in reset and while it is programmed.
  Without it the display is fed noise at those moments. To the 3.3 V pin,
  not to 5 V: nothing on the 5 V side leads back to a Teensy pin.
- The display draws about 60 mA with its backlight on and 3 mA with it off
  (data sheet), from the 5 V supply.

**The display's own settings.** The SerLCD keeps its baud rate, backlight
level, LCD type and splash screen in its own EEPROM, and changes them when it
receives the byte 0x7C followed by another. The firmware never sends 0x7C;
whatever is not a printable character, and `|` (which is 0x7C), goes out as
`?`. Noise on RX can still be taken for such an order, which is what R3 is
for. A display that has ended up at another baud rate shows nothing or
rubbish. Its data sheet gives the way back: Ctrl-R (0x12) sent at 9600 baud
while the splash screen is up, the first half second after power-up, returns
it to 9600. The firmware does not do that for you.

**Switching it off, and its settings**, in the Teensy 4.0 section of
`config.h`:

| Setting | Value | What it is |
| --- | --- | --- |
| `HAS_STATUS_LCD` | 1 | 0 leaves the display out of the build altogether, and pins 0 and 1 alone. With 1 and no display fitted, the text goes out of pin 1 to nobody |
| `STATUS_LCD_TX_PIN` | 1 | a UART transmit pin other than the WS2812's: 1, 8, 17 or 20 |
| `STATUS_LCD_BAUD` | 9600 | the SerLCD's baud rate as it leaves the factory |
| `STATUS_LCD_STARTUP_MS` | 1000 | nothing is sent for this long after power-up, while the display shows its splash screen (500 ms) |
| `STATUS_LCD_INTERVAL_MS` | 250 | how often the screen is put together and compared with what the display shows |
| `STATUS_LCD_PAGE_MS` | 4000 | how long line 2 stays on the LEDs, then on the counts |
| `STATUS_LCD_REPAINT_MS` | 10000 | how often the whole screen is sent again |

The display cannot be read, so the firmware does not know whether one is
there or what it shows. A display switched on after the controller, or one
that lost a character, is put right by the next whole screen: within ten
seconds.

**What it costs the LEDs.** It is built to cost them nothing
(`status_lcd.h` has the detail):

- It never waits. Text is handed to the display's UART only when the UART's
  buffer has room for all of it at that moment; otherwise it stays owed until
  a later pass of the main loop. A write to a serial port waits only when the
  buffer is full, and it is never given a full one.
- It is written between frames, never while the stream driver is sending
  one, and only what changed is sent: a few bytes when a count moves, 36 for
  the whole screen.
- Everything shown is a number the firmware keeps anyway (`fps`, `load`, the
  frames-cut count of INFO_STATS). Nothing is counted or measured for the
  display.
- The display's UART interrupts at the Teensy core's ordinary priority (64).
  The UART that sends the WS2812 data interrupts at the highest (0), so it
  cuts in on the display's and is not held up by it.

On the host, with a stand-in for the display's UART, the tests show that the
LEDs and the host get the same from a build with the display and one
without, byte for byte, and the same again when the display's UART takes
nothing at all. They cannot show timing on the wire. To check that on the
board: with the display running, the `fps` and `load` controls should read as
they do from a build with `HAS_STATUS_LCD` 0, and no frame should be cut
short (the display would say `cut`; INFO_STATS counts them as "buffer
overflows").

With the display the Teensy 4.0 image is about 4.6 KB of code larger (some
2.7 KB the display's own, the rest the core's serial driver, which the build
did not use before) and uses about 1.2 KB more RAM.

## Build and upload

```bash
make build                  # Nano with the old bootloader (default BOARD)
make build-uno
make build-nano
make build-teensy32
make build-teensy40
make upload PORT=/dev/ttyUSB0
make upload-teensy32
make upload-teensy40
```

## Using it

The device runs on its own from power-up: default is a rainbow at a quarter
brightness on 60 WS2812 pixels, or on the 16 x 16 matrix with a Teensy 4.0.
Everything else is set over the serial protocol, for example with the CLI:

```bash
python -m ltp_serial_cli /dev/ttyUSB0 info                    # lists the controls
python -m ltp_serial_cli /dev/ttyUSB0 control num_pixels 144
python -m ltp_serial_cli /dev/ttyUSB0 control local_mode Fire
python -m ltp_serial_cli /dev/ttyUSB0 control intensity 200
python -m ltp_serial_cli /dev/ttyUSB0 control save            # keep across power cycles
```

On a Teensy 4.0, also:

```bash
python -m ltp_serial_cli /dev/ttyACM0 control local_mode Fireworks
python -m ltp_serial_cli /dev/ttyACM0 control count 5         # five shells at a time
python -m ltp_serial_cli /dev/ttyACM0 info                    # the `load` control shows the cost
```

Under `ltp-serial-sink` it appears in the controller like any serial device,
with its controls on the Sinks page.

### What it does with pixel data

Nothing, unless it is a Teensy 4.0 with `frame_buffer` on (next section). The
firmware sets the `CAPS_NO_PIXEL_INPUT` capability; pixel commands and SHOW
are read and dropped without a reply (NAK `ERR_NOT_SUPPORTED` if the packet
asked for an ACK). `ltp-serial-sink` sees the capability and sends it no
frames. On a Teensy 4.0 it switches `frame_buffer` on when a route to the
device starts, and off again when the route stops (next section); on the
other boards it refuses the route.

`GET_PIXELS` does work: a pattern is a function of position and time, so the
firmware recalculates the requested pixels of the current frame.

## Stream or frame buffer (Teensy 4.0)

The experiment is to do without a frame buffer; the Teensy 4.0 has the RAM to
have one anyway. Its `frame_buffer` control switches between the two while
the board runs:

| `frame_buffer` | off (factory setting) | on |
| --- | --- | --- |
| A frame is | calculated pixel by pixel as it is sent; nothing is kept | drawn into RAM, then sent from there |
| Sent by | this firmware's driver: a ring fed as the pixels are calculated, emptied by interrupt | PJRC's WS2812Serial library, unmodified: DMA from the buffer |
| On the wire | pin 14, 4 Mbit/s UART, 30 us per pixel | the same pin, UART and bit timing |
| Patterns | all 18 | all 18, the same frames |
| Pixel data from the host | dropped | taken |
| LEDs | WS2812, APA102, LPD8806; up to 4000 | WS2812; up to 256 (`FRAME_BUFFER_PIXELS` in `config.h`, the size of the panel) |
| RAM that depends on the LED count | none | 21 bytes per LED, 5.4 KB for 256: the frame, the library's copy of it, the UART characters, and room for one packet with a whole frame |

```bash
python -m ltp_serial_cli /dev/ttyACM0 control frame_buffer on
python -m ltp_serial_cli /dev/ttyACM0 fill 255 0 0                  # pixels from the host: the pattern stops
python -m ltp_serial_cli /dev/ttyACM0 rainbow
python -m ltp_serial_cli /dev/ttyACM0 read -c 4                     # what the host put there
python -m ltp_serial_cli /dev/ttyACM0 control local_mode Rainbow    # back to the patterns
python -m ltp_serial_cli /dev/ttyACM0 control frame_buffer off
python -m ltp_serial_cli /dev/ttyACM0 control save                  # kept like any other setting
```

With it on:

- **Patterns run as before.** Each frame is drawn into the buffer by the
  same engine, then sent; `fps` reads as before, `load` reads 0.
- **The host can take the LEDs.** `PIXEL_SET_ALL`, `PIXEL_SET_RANGE`,
  `PIXEL_FRAME` and `SHOW` are carried out, as in `ltp_328p_dual`; the
  other pixel commands get NAK `ERR_NOT_SUPPORTED`. The first one stops the
  pattern and clears the buffer. Pixels are numbered row by row from the top
  left, as `matrix_width` and `matrix_layout` describe the panel, and are
  shown on `SHOW`, or as each command arrives with `auto_show` on. The
  `brightness` control dims them as they are shown. With `frame_ack` on,
  `SHOW` is answered with `FRAME_ACK`.
- **A pattern takes them back** when `local_mode` is set, to anything, and
  when `frame_buffer` is switched.
- **`ltp-serial-sink` can stream to it, and switches it on to do so**
  (since 2026-12-11; the owner: "yes, switch back off when the route
  stops"). The `CAPS_NO_PIXEL_INPUT` capability is cleared while
  `frame_buffer` is on. When a route to the device starts and
  `frame_buffer` is off, the sink switches it on, and when the last of its
  routes stops it switches it off again, so the panel goes back to its
  pattern. It is never saved: a power cycle brings back the stored mode.
  Tested against a stand-in for the device (`tests/test_sink/`), and on the
  board with the 16 x 16 panel (owner, 2026-12-11: "works").
  - Switched on by hand before the route, or set by hand while it runs, it
    is left as it is when the route stops.
  - If the device restarts during the route it comes up in its stored mode;
    the sink switches it on again.
  - If the device refuses (more than 256 LEDs, or not WS2812), the route is
    refused, with that reason in the sink's log.
  - A route that ends without the controller saying so (the controller
    stops, or the network goes) lapses: once its connection is closed and no
    pixel data has come for 30 s, the sink switches it off (since
    2026-12-15; before, it stayed on). If data comes after all, the sink
    switches it on again.
  - Of two routes that share the sink, each is stopped by itself, so the
    last one to end switches it off.

  The CLI connects afresh for every command and switches nothing.
- **What does not fit is refused**, not cut down: `num_pixels` above 256 or
  an `led_type` other than WS2812 while it is on, and switching it on while
  either is set. A `PIXEL_FRAME` too long for the buffer gets NAK
  `ERR_BUFFER_OVERFLOW`.

The two drivers take turns at the UART. On a switch the firmware lets the
frame on the wire finish and latch, then sets the UART up again for the
other driver, so the panel sees whole frames either side.

## How the frame is sent

### ATmega328P, WS2812

An older WS2812 takes a gap of 6-9 us in the data as the end of the frame, so
the pattern cannot simply be calculated between pixels: most patterns need
longer than that on a 16 MHz AVR.

Instead a timer interrupt sends one bit every 68 CPU cycles (4.25 us). The
pulse is cycle-counted inside the handler; between interrupts the foreground
calculates pixels and feeds them through a 16-byte FIFO. Pattern code is
therefore ordinary C++ with no cycle counting. The handler also takes one
host byte from the UART per LED byte, so commands sent during a frame are not
lost.

Measured on a simulated ATmega328P (`make sim-test`), not on hardware:

| | |
| --- | --- |
| Frame time | 102 us per pixel: 60 pixels 6 ms, 300 pixels 31 ms, 1000 pixels 102 ms |
| Longest low time within a frame | 68 cycles, 4.25 us |
| Pulse widths | 5 cycles (312 ns) and 13 cycles (812 ns) |
| Shortest bit period each pattern keeps up with | 50-54 cycles for most, 56 for Noise, 58-60 for Fire and for Ripple on a matrix |

If a pattern cannot keep up, the frame is cut short, the counter in
`INFO_STATS` ("buffer overflows") goes up and the bit period is lengthened by
4 cycles, to at most 76, until the pattern is changed. The default of 68
leaves 8 cycles over the slowest pattern. The simulator enters an interrupt
2 cycles sooner than the chip does, which is the reason for the margin.

### ATmega328P, APA102

Bit-banged with direct port writes; the clock is ours, so there is nothing to
keep up with. About 50 us per pixel with the pattern (simulated, Plasma).

### Teensy 3.2

The Cortex-M4 calculates a pixel in a few microseconds, so WS2812 is
bit-banged against the cycle counter with the pattern calculated between
pixels, interrupts off for the frame (USB holds the host's data meanwhile):
30 us per pixel on the wire plus the calculation. APA102 and LPD8806 go out
over hardware SPI.

**The Teensy 3.2 build compiles but has not been run**, on hardware or in a
simulator. Its pattern engine is the same source the tests cover, and the
engine as this board's compiler builds it produces the same frames as the
host build when run in a CPU emulator (see Tests). Its output timing follows
Adafruit_NeoPixel's for this processor.

### Teensy 4.0

The data line never waits for a calculation here. A UART sends the frame: at
4 Mbit/s with its output inverted, one UART character (start bit, eight data
bits, stop bit: 2.5 us) is two WS2812 bits, the encoding of PJRC's
WS2812Serial library. Unlike that library nothing is stored per LED. The
foreground calculates a pixel, turns it into twelve characters and puts them
in a 256-character ring; the UART's transmit interrupt moves them from the
ring into its 4-character FIFO.

| | |
| --- | --- |
| Frame time | 30 us per pixel whatever the pattern costs: 300 pixels 9 ms, 4000 pixels 120 ms |
| Bit timing | 0: 0.25 us high, 1.0 us low. 1: 1.0 us high, 0.25 us low |
| Time a pattern has per pixel | 30 us on average, 18 000 CPU cycles at 600 MHz |
| One slow pixel | absorbed: the ring holds 21 pixels and starts 16 ahead |
| Interrupt latency tolerated | 7.5 us before the line pauses at all; the handler has the highest priority |

That budget is what the extended patterns spend. Counted on the engine as
this board's compiler builds it, run in a CPU emulator
(`python tests/test_firmware/arm_emu.py`):

| Pattern, heaviest settings | Instructions per pixel | Share of the pixel time at a pessimistic 2 cycles per instruction |
| --- | --- | --- |
| Base patterns | 70 to 180 | 1 to 2 % |
| Lava Lamp | 250 strip, 420 matrix | 3 %, 5 % |
| Bounce | 230 strip, 1150 matrix | 3 %, 13 % |
| Meteors | 580 strip, 270 matrix | 7 %, 3 % |
| Aurora | 780 strip, 800 matrix | 9 % |
| Raindrops | 380 strip, 1980 matrix | 4 %, 22 % |
| Fireworks | 1170 strip, 2040 matrix | 13 %, 23 % |

These are instruction counts, not timings: the emulator does not model how
long an instruction takes. On the board itself the read-only `load` control
gives the real figure: the time spent calculating as a percentage of the time
the pixels take on the wire, for the last frame. A pattern keeps up while it
stays under 100.

If a pattern does not keep up, the ring runs dry, the frame is cut short at a
pixel boundary and the "buffer overflows" counter in `INFO_STATS` goes up.
Unlike the 328P build, this one cannot slow its bit clock to compensate.

Interrupts stay on during a frame, so USB and `millis()` are unaffected. Host
commands are handled between frames; one sent during a 4000-pixel frame waits
up to 120 ms.

**On a board (2026-12-02).** The build was loaded on a Teensy 4.0 wired to
the 16 x 16 panel. In a first test the firmware ran - it answered the CLI,
took the extended patterns, and its statistics showed about 62 frames a
second with none cut short - but the panel did not show the pattern. The
`frame_buffer` control was added that day to tell the circuit from this
driver (First power-up, step 4). With that build loaded the owner reported:
"even the first version works now, so the Teensy 4.0 circuit is good." So
the panel shows the patterns as this driver sends them, on the fly, and the
circuit is proven.

The first test failed on the bench, not in the firmware. The owner, the
same day: "The first test failed because the power supply GND was
disconnected." This driver (`ws2812_teensy4.h`) is the same file in both
builds.

**`load` on the board (2026-12-11).** Read off the status display, 16 x 16
panel, WS2812, `frame_buffer` off, Fireworks: 1 to 5 % with the factory
settings (`count` 2), 8 to 12 % with `count` 8 (the owner; `intensity` and
`scale` were not noted). The emulator's worst frame for Fireworks on the
matrix, at `count` 8, `intensity` 255 and `scale` 8, is 23 % counted at 2
cycles per instruction, so the board spends about one cycle per
instruction, or the readings missed the worst frames: the display shows
the last frame's figure every 250 ms, and Fireworks changes a lot from frame
to frame. Either way the heaviest pattern uses an eighth of the time it has.

Not measured on the board: the bit timing, the `load` of the other
patterns, anything beyond 256 LEDs.

What had been checked without a board:

- the pattern engine, compiled with this board's compiler and flags, produces
  the same frames as the host build for all 18 patterns (CPU emulator);
- the driver's logic - encoding, ring, interrupt handler, cutting a frame
  short - against a model of the UART, with the characters it transmits
  decoded as a WS2812 would see them
  (`tests/test_firmware/test_ws2812_teensy4.py`).

The model is the UART as I read the reference manual and the Teensy core;
the run on the board agrees with it as far as a panel showing the patterns
can. The baud rate, inversion, FIFO and pin set-up are the ones WS2812Serial
uses; feeding the UART from a ring by interrupt, in place of that library's
DMA from a frame buffer, is new here.

## Limits

- **Frame buffer on the Teensy 4.0 only**, WS2812 only, and no more LEDs than
  `FRAME_BUFFER_PIXELS`. The other boards have neither the RAM for it nor a
  proven driver to hand it to.
- **Teensy 4.0 patterns on other boards.** The extended patterns are compiled
  only for the Teensy 4.0. The Teensy 3.2 calculates between pixels, where
  they would not fit, and the 328P is far too slow.
- **UART boards and long WS2812 frames.** While a frame goes out, received
  bytes wait in a 128-byte buffer. Commands are short and fit; a pixel stream
  aimed at the device does not. If the buffer overruns, input is ignored
  until the line has been quiet for 20 ms, so that the middle of a broken
  packet is not taken for a command.
- **Sending the control list** (about 1 KB at 115200 baud) holds the pattern
  for under 0.1 s on the 328P.
- **`millis()`** on the 328P misses the time of each WS2812 frame and has it
  added back afterwards; it is correct to about a millisecond per frame.

## Tests

| Board | What runs | How |
| --- | --- | --- |
| ATmega328P | The firmware image on a simulated chip: protocol, every pattern against the host build, WS2812 waveform cycle by cycle | `make sim-test`, see [sim/README.md](sim/README.md) |
| Teensy 3.2 | The pattern engine as its compiler builds it, in a CPU emulator: frames equal the host build's | `pytest tests/test_firmware/test_stream_fx_arm.py` |
| Teensy 4.0 | The same, plus instructions per pixel against the pixel time, plus the WS2812 driver against a model of the UART | `pytest tests/test_firmware` |
| Teensy 4.0, `frame_buffer` | The whole sketch built for the host with a stand-in for the board, driven through the protocol: switching, pixel commands, errors, stored settings. The frame buffer against the wiring table | `pytest tests/test_firmware/test_stream_host.py tests/test_firmware/test_frame_buffer.py` |
| Teensy 4.0, status display | The whole sketch built for the host, with and without the display. The display's UART is a buffer the size of the core's, emptied at 9600 baud; a model of the SerLCD reads what goes into it. What the two lines say, what is sent and when, that a write is never made without room, and that the LEDs and the host get the same either way | `pytest tests/test_firmware/test_status_lcd.py` |

`pytest tests/test_firmware/test_special_variants.py` is about no board: it
reads the sources of every sketch and fails if one that is not a special
variant has taken up any of the no-buffer code.

The emulator tests need the Teensy core (`make setup-teensy`) and the Unicorn
CPU emulator (`pip install unicorn`); they are skipped without them. Only the
328P test runs a whole firmware image. For the Teensy boards nothing replaces
a run on the hardware. That goes for `frame_buffer` in particular: the tests
show which driver is asked to send what, not that WS2812Serial, or the
hand-over of the UART between the two drivers, works on the pin. And for the
status display: the tests show what the sketch hands to the display's UART,
not that a SerLCD reads it, nor that the WS2812 line keeps its timing
meanwhile.
