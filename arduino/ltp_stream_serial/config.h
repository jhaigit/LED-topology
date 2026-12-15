/**
 * LTP Stream (serial) - board configuration
 *
 * Pattern-only LED controller: it speaks LTP serial protocol v2 but takes no
 * pixel data. Every pixel is calculated while the frame is being sent, so no
 * RAM is spent per LED and the pixel count is limited by frame rate alone.
 *
 * Boards:
 *   - ATmega328P (Arduino Uno / Nano): WS2812 on D8, APA102 on D3 (data) and
 *     D2 (clock) - the wiring of ltp_328p_dual. Host link: UART, 115200 baud.
 *   - Teensy 3.2: WS2812 on pin 2, APA102 or LPD8806 on hardware SPI
 *     (11 = data, 13 = clock). Host link: USB serial.
 *   - Teensy 4.0: WS2812 on pin 14 (a UART transmit pin), APA102 or LPD8806
 *     on hardware SPI (11 = data, 13 = clock). Host link: USB serial. Fast
 *     enough for the extended patterns of LtpStreamFx. Set up for a 16 x 16
 *     WS2812 matrix behind a 74AHCT125; the circuit is drawn in its section
 *     below. It alone can also keep frames in RAM and take pixel data, when
 *     its frame_buffer control is on (HAS_FRAME_BUFFER), and it alone has a
 *     status display, a 16 x 2 serial LCD on pin 1 (HAS_STATUS_LCD).
 */

#ifndef LTP_STREAM_SERIAL_CONFIG_H
#define LTP_STREAM_SERIAL_CONFIG_H

// ============================================================================
// COMMON
// ============================================================================

#define SERIAL_BAUD             115200

#define FIRMWARE_VERSION_MAJOR  1
#define FIRMWARE_VERSION_MINOR  2   // 1.1: frame_buffer control on the Teensy 4.0. 1.2: its status display
#define FIRMWARE_NAME           "ltp-stream"

// Without a frame buffer, no command this firmware acts on carries more than
// a device name (15 bytes). Longer packets - pixel frames - are read and
// discarded unstored. A board with a frame buffer needs room for a frame:
// MAX_PAYLOAD_SIZE, at the end of this file.
#define COMMAND_PAYLOAD_SIZE    32

// PIXEL_FRAME payload: strip id, start (2 bytes), count (2 bytes), then
// 3 bytes per pixel.
#define PIXEL_FRAME_HEADER_SIZE 5

// Where the settings live in EEPROM. Not address 0, so the settings of
// ltp_328p_dual or ltp_serial_v2 survive on a board that is reflashed
// between the two firmwares.
#define EEPROM_CONFIG_ADDR      128

// Quiet time on the data line that makes the LEDs show a frame. Newer WS2812B
// need 280 us; older ones and SK6812 need less.
#define LED_LATCH_US            300

// A frame that never changes (Off, Solid) is sent again at this interval, so
// a strip that lost power for a moment recovers.
#define STATIC_REFRESH_MS       1000

// The largest pixel read-back one response can carry: the host accepts
// payloads up to 4096 bytes, 5 of them header.
#define MAX_READBACK_PIXELS     1363

// ============================================================================
// ATMEGA328P (Arduino Uno, Nano)
// ============================================================================

#if defined(__AVR_ATmega328P__)

#define BOARD_AVR               1
#define DEVICE_NAME             "LTP-Stream-328P"

// No frame buffer, so this is a frame-rate limit, not a RAM limit: a WS2812
// frame takes 102 us per pixel, 1000 pixels refresh about 10 times a second.
#define MAX_PIXELS              1000

// The LEDs the factory settings describe: a strip. 60 at the default quarter
// brightness draw well under 1 A, so a first power-up from USB is safe.
#define DEFAULT_NUM_PIXELS      60
#define DEFAULT_MATRIX_WIDTH    1
#define DEFAULT_MATRIX_LAYOUT   0

// WS2812 data on D8 = PB0. The bit clock interrupt drives this pin with
// single sbi/cbi instructions, which need the port and bit at compile time.
#define WS2812_PORT             PORTB
#define WS2812_DDR              DDRB
#define WS2812_BIT              0
#define WS2812_PIN_NUMBER       8

// WS2812 bits are sent by a timer interrupt, one bit per period, and the
// pattern is calculated in the time between. The period, in CPU cycles at
// 16 MHz, sets the longest low time on the data line (period - 5 cycles, plus
// a few of jitter) and the calculation time per pixel.
//   68 cycles: 4.0 us low, 102 us per pixel.
// WS2812 made before about 2017 latch after 6-9 us of low, so stay under
// 80 cycles. Measured on a simulated 328P (make sim-test), the heaviest
// patterns (Fire, Ripple on a matrix) keep up down to 60 cycles and the
// lightest down to 52; 68 leaves room for the few cycles by which the real
// chip enters an interrupt later than the simulator. If a pattern still
// cannot keep up, the frame is cut short and the period grows by
// WS2812_BIT_PERIOD_STEP, up to WS2812_BIT_PERIOD_MAX, until the pattern is
// changed.
#define WS2812_BIT_PERIOD       68
#define WS2812_BIT_PERIOD_MAX   76
#define WS2812_BIT_PERIOD_STEP  4

// APA102 on D3 = PD3 (data) and D2 = PD2 (clock), bit-banged with direct
// port writes: about 27 us per pixel, 15 times faster than digitalWrite.
#define APA102_PORT             PORTD
#define APA102_DDR              DDRD
#define APA102_DATA_BIT         3
#define APA102_CLOCK_BIT        2
#define APA102_DATA_PIN_NUMBER  3
#define APA102_CLOCK_PIN_NUMBER 2

#define HAS_LPD8806             0
#define HAS_LOAD_CONTROL        0
// 2 KB of RAM: no frame buffer, which is why this firmware exists.
#define HAS_FRAME_BUFFER        0
// One UART, and it is the host link: no status display.
#define HAS_STATUS_LCD          0

// Heartbeat on the built-in LED (D13), free because nothing here uses SPI.
#define HEARTBEAT_PIN           13
#define HEARTBEAT_INTERVAL_MS   500

// ============================================================================
// TEENSY 3.x (Teensy 3.2)
// ============================================================================

#elif defined(KINETISK)

#define BOARD_TEENSY            1
#define DEVICE_NAME             "LTP-Stream-T32"

// Frame-rate limit only: a WS2812 pixel is 30 us on the wire, so 4000 pixels
// take a little over 120 ms.
#define MAX_PIXELS              4000

// The LEDs the factory settings describe: a strip, as on the 328P.
#define DEFAULT_NUM_PIXELS      60
#define DEFAULT_MATRIX_WIDTH    1
#define DEFAULT_MATRIX_LAYOUT   0

// WS2812 data: pin 2, strip 1 of an OctoWS2811 adaptor board.
#define WS2812_PIN_NUMBER       2

// Clocked LEDs on hardware SPI: 11 = data, 13 = clock. Pin 13 is also the
// built-in LED, which is why the Teensy builds define no HEARTBEAT_PIN: see
// "Heartbeat LED" in the README before adding one.
#define APA102_DATA_PIN_NUMBER  11
#define APA102_CLOCK_PIN_NUMBER 13
// Clock rates ltp_serial_v2 runs these strips at; long or unshielded wiring
// sets the limit before the LED chips do.
#define APA102_SPI_HZ           4000000
#define LPD8806_SPI_HZ          2000000

#define HAS_LPD8806             1
#define HAS_LOAD_CONTROL        0
#define HAS_FRAME_BUFFER        0
// The status display is the Teensy 4.0 build's (status_lcd.h).
#define HAS_STATUS_LCD          0

// ============================================================================
// TEENSY 4.x (Teensy 4.0)
// ============================================================================
//
// The circuit this build is set up for: a Teensy 4.0, one gate of a 74AHCT125
// and a 16 x 16 panel of WS2812B, its 256 LEDs wired as one chain.
//
//    Teensy 4.0               74AHCT125, gate 1                 16 x 16 WS2812B
//
//                                  +5 V                              +5 V
//                                   |                                 |
//                                14 | VCC                             |
//                              +----+----+                      +-----+-----+
//    pin 14 (TX3) ----+--------| 2  1A   |                      |           |
//    3.3 V logic      |        |    1Y 3 |-----[ R2 100R ]------| DIN       |
//                    [R1]   +--| 1  1OE  |                      |           |
//                    10k    |  +----+----+                      +-----+-----+
//                     |     |     7 | GND                             | GND
//    GND -------------+-----+-------+---------------------------------+----- 0 V
//
//    C1  100 nF ceramic from pin 14 to pin 7 of the 74AHCT125, at the chip.
//    C2  1000 uF electrolytic, 10 V or more, across +5 V and GND where power
//        enters the panel.
//    Unused gates: pins 4, 5, 9, 10, 12 and 13 to GND; pins 6, 8 and 11 open.
//
// With the status display (HAS_STATUS_LCD, further down), gate 2 of the same
// chip carries the text to it, and pin 5 is no longer tied to GND:
//
//    Teensy 4.0               74AHCT125, gate 2                 SerLCD v2.5
//
//    3.3 V ----------[R3]--+                                    5V  --- +5 V
//                    10k   |   +---------+                      GND --- 0 V
//    pin 1 (TX1) ----------+---| 5  2A   |
//    3.3 V logic               |    2Y 6 |--------------------- RX
//                    GND ------| 4  2OE  |
//                              +---------+
//
//   R3         holds the buffer's input high, which is how a serial line
//              rests, while the Teensy is not driving the pin: in reset and
//              while it is programmed. Without it the display is fed noise,
//              and it takes some bytes as orders to change settings that it
//              stores (its baud rate among them). To the Teensy's 3.3 V pin,
//              not to 5 V.
//   gate 2     The display runs on 5 V and its data sheet asks for "TTL
//              level" without a figure; behind the buffer the question of
//              whether 3.3 V is enough does not arise.
//
// What each part is for:
//   74AHCT125  A WS2812B on 5 V needs 3.5 V (0.7 x its supply) to see a high
//              and the Teensy gives 3.3 V. On 5 V this buffer takes 2.0 V as
//              a high and drives its output to 5 V. It has to be an AHCT or
//              HCT part: a 74AHC125 or 74HC125 needs 3.5 V itself. Pin 1
//              (1OE, active low) to GND switches gate 1 on.
//   R1         holds the buffer's input low while the Teensy is not driving
//              the pin - in reset and while it is programmed - so the panel
//              is not fed noise.
//   R2         damps ringing on the wire to the panel. Fit it at the buffer
//              and keep that wire short: a WS2812 "0" is a 0.25 us pulse.
//   C1, C2     charge close at hand for the buffer's edges and for the
//              panel's steps in current.
//
// Power. The buffer runs from the panel's 5 V supply, so it never drives the
// DIN of a panel that has no power. All grounds are joined. The Teensy is
// powered by USB with VIN left open, or by the 5 V supply through VIN; with
// the supply on VIN, cut the VUSB-VIN pads under the board before USB is
// plugged in as well, or the supply and the computer feed each other. Teensy
// 4.0 pins do not tolerate 5 V: nothing on the 5 V side leads back to one.
//
// Supply current, calculated from the frames the patterns produce, at 20 mA
// per colour at full level and 1 mA per LED idle (every pattern: README):
//   brightness 64, the default    2.0 A rainbow, 3.1 A worst pattern,  4.1 A white
//   brightness 255                7.2 A rainbow, 11.5 A worst pattern, 15.6 A white
// The supply on the bench is a lab supply limited to 5 A: by these figures
// white reaches the limit above brightness 78, the worst pattern above 108.
// The firmware does not limit the current.

#elif defined(__IMXRT1062__)

#define BOARD_TEENSY            1
#define DEVICE_NAME             "LTP-Stream-T40"

// Frame-rate limit only: a WS2812 pixel is 30 us on the wire, so 4000 pixels
// take 120 ms.
#define MAX_PIXELS              4000

// The LEDs the factory settings describe: the panel. Its chain runs in rows
// of PANEL_COLUMNS, each row in the opposite direction to the one before
// (serpentine), and the first LED is taken to be top left. The matrix_layout
// control covers the other ways of mounting the panel (README).
#define PANEL_COLUMNS           16
#define PANEL_ROWS              16
#define DEFAULT_NUM_PIXELS      (PANEL_COLUMNS * PANEL_ROWS)
#define DEFAULT_MATRIX_WIDTH    PANEL_COLUMNS
#define DEFAULT_MATRIX_LAYOUT   FX_LAYOUT_SERPENTINE

// WS2812 data comes from a UART, so it has to be a UART transmit pin: 1, 8,
// 14, 17 or 20 on the Teensy 4.0 (ws2812_teensy4.h has the table). The
// Teensy 3.2 build uses pin 2, which is no UART pin on this board. Pin 14 is
// also strip 2 of an OctoWS2811 adaptor board, whose 74HCT245 does the job
// of the 74AHCT125 above; pins 8 and 20 are its strips 4 and 6.
#define WS2812_PIN_NUMBER       14

// Clocked LEDs on hardware SPI: 11 = data, 13 = clock, as on the Teensy 3.2.
#define APA102_DATA_PIN_NUMBER  11
#define APA102_CLOCK_PIN_NUMBER 13
#define APA102_SPI_HZ           4000000
#define LPD8806_SPI_HZ          2000000

#define HAS_LPD8806             1
// The `load` control: how much of each pixel's time on the wire the pattern
// took to calculate. See ws2812_teensy4.h.
#define HAS_LOAD_CONTROL        1

// The frame_buffer control: with it on, frames are held in RAM and sent the
// ordinary way, by PJRC's WS2812Serial library, and pixel data from the host
// is accepted as well. Same pin, same UART, same waveform as with it off; see
// ws2812_buffer_teensy4.h. The buffer is the size of the panel. With
// frame_buffer on, a frame is always this many LEDs and there cannot be
// more; with it off there is no such number.
#define HAS_FRAME_BUFFER        1
#define FRAME_BUFFER_PIXELS     (PANEL_COLUMNS * PANEL_ROWS)

// The status display: a 16 x 2 character LCD behind a SparkFun SerLCD v2.5
// serial backpack, showing the pattern, the LEDs the controller is set up
// for and the frame rate (status_lcd.h says what, and why it costs the LEDs
// nothing). 0 here leaves it out of the build altogether, and pins 0 and 1
// alone. A build without a display fitted may leave it at 1: the text then
// goes out of pin 1 to nobody. The #ifndef lets a build say so from outside
// (-DHAS_STATUS_LCD=0), which is how the tests build both.
#ifndef HAS_STATUS_LCD
#define HAS_STATUS_LCD          1
#endif

// The display's data comes from a UART of its own, so this is a UART
// transmit pin other than the WS2812's: 1, 8, 17 or 20 while the WS2812 has
// 14. The UART's receive pin goes with it and is not used: 0 with pin 1 (7
// with 8, 16 with 17, 21 with 20). Leave that pin unconnected.
#define STATUS_LCD_TX_PIN       1

// The SerLCD's baud rate as it leaves the factory. It can be set higher, but
// only by an order it stores, and 9600 is plenty: a whole screen is 36 bytes.
#define STATUS_LCD_BAUD         9600

// Nothing is sent for this long after power-up. The display shows its splash
// screen for the first 500 ms and its data sheet does not say what it makes
// of characters that arrive meanwhile, except that one of them resets its
// baud rate.
#define STATUS_LCD_STARTUP_MS   1000

// How often the screen is put together again and compared with what the
// display shows: the longest a change of pattern waits to be seen.
#define STATUS_LCD_INTERVAL_MS  250

// How long line 2 shows the LEDs before it shows the counts, and back.
#define STATUS_LCD_PAGE_MS      4000

// How often the whole screen is sent whether it changed or not. The display
// cannot be asked what it shows, so this is what puts right a display that
// was switched on after the controller or lost a character: the longest it
// stays wrong.
#define STATUS_LCD_REPAINT_MS   10000

#else
#error "ltp_stream_serial supports ATmega328P (Uno, Nano), Teensy 3.x and Teensy 4.x"
#endif

// ============================================================================
// DERIVED
// ============================================================================

// The longest packet payload kept. With a frame buffer: one PIXEL_FRAME that
// fills it.
#if HAS_FRAME_BUFFER
#define MAX_PAYLOAD_SIZE        (PIXEL_FRAME_HEADER_SIZE + 3 * FRAME_BUFFER_PIXELS)
#else
#define MAX_PAYLOAD_SIZE        COMMAND_PAYLOAD_SIZE
#endif

// The firmware's name as the build info gives it (INFO_BUILD, `info` in the
// CLI): "+LCD" after it when the status display is built in, so the host can
// tell which build a board runs. The display is never read, so the firmware
// cannot say whether one is fitted, only that it is built to drive one.
// Fifteen characters at most: sendInfoBuild() cuts the rest.
#if HAS_STATUS_LCD
#define FIRMWARE_BUILD_NAME     FIRMWARE_NAME "+LCD"
#else
#define FIRMWARE_BUILD_NAME     FIRMWARE_NAME
#endif

#endif // LTP_STREAM_SERIAL_CONFIG_H
