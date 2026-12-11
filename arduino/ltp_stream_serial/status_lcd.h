/**
 * LTP Stream (serial) - status display
 *
 * A 16 x 2 character LCD on a serial backpack (SparkFun SerLCD v2.5) showing
 * what the controller is doing. It belongs to the Teensy 4.0 build and is
 * switched by HAS_STATUS_LCD in config.h; without it none of this is
 * compiled.
 *
 * Line 1 is the pattern on show (the local_mode control), with "cycle" at
 * the right while cycle mode steps through the patterns, or "Host pixels"
 * while the LEDs show pixels the host sent. Line 2 changes every
 * STATUS_LCD_PAGE_MS between the LEDs the controller is set up for and how
 * the frames are going:
 *
 *     Rainbow              Rainbow              Fireworks  cycle
 *     16x16 S   WS2812     62 fps  load 21%     60 px     APA102
 *
 * After the size of a matrix: S for serpentine, V for wired along columns,
 * B for first LED in the bottom row. The counts: frames per second; "load",
 * the share of a pixel's time on the wire spent calculating it (WS2812,
 * frame_buffer off); "buffer" with frame_buffer on; and "cut" with the
 * number of frames cut short since power-up, once there has been one.
 *
 * The display must cost the LEDs nothing. How that is kept:
 *
 *   - It never waits. Text is handed to the UART only when the UART's buffer
 *     has room for all of it at that moment; if not, it stays owed until a
 *     later pass of loop(). The core's write() blocks on a full buffer and on
 *     nothing else, and is never given one.
 *   - It is written from loop() only, between frames. No frame of the stream
 *     driver is in progress then.
 *   - The work is small and rare. The screen is put together every
 *     STATUS_LCD_INTERVAL_MS and compared with what the display already
 *     shows, and only the part of a line that differs is sent. On the other
 *     passes of loop() it is a few additions and comparisons.
 *   - Everything shown is a number the firmware keeps anyway. Nothing is
 *     counted or measured for the display.
 *   - The display's UART interrupts at the core's usual priority, 64; the
 *     UART that sends the WS2812 data interrupts at priority 0 (see
 *     ws2812_teensy4.h) and so cuts in on it. The core switches interrupts
 *     off around its UART bookkeeping for a few instructions at a time,
 *     against the 7.5 us the WS2812 interrupt has.
 *
 * The display is never read, so the firmware cannot tell whether one is
 * fitted, and a display that missed something (it was switched on late, or a
 * character was lost) cannot say so. For that the whole screen is sent
 * again every STATUS_LCD_REPAINT_MS.
 */

#ifndef LTP_STREAM_STATUS_LCD_H
#define LTP_STREAM_STATUS_LCD_H

#if defined(BOARD_AVR)
#error "the status display needs a UART of its own; the ATmega328P has one, and it is the host link"
#endif

// ============================================================================
// THE DISPLAY
// ============================================================================

#define LCD_COLUMNS            16
#define LCD_ROWS               2

// SerLCD v2.5, from SparkFun's data sheet of 2006. A byte is shown as a
// character at the cursor, which then moves on, except for two:
//   0xFE  the next byte is a command for the LCD controller (HD44780). The
//         one used here moves the cursor: 0x80 plus a position, where the
//         first line is positions 0-15 and the second 64-79.
//   0x7C  the next byte changes a setting (baud rate, backlight, LCD type,
//         splash screen) that the display keeps in its own EEPROM. Never
//         sent: a display set to another baud rate looks dead.
#define SERLCD_COMMAND         0xFE
#define SERLCD_SET_CURSOR      0x80
#define SERLCD_ROW_2_POSITION  64
#define SERLCD_SETTING         0x7C
#define SERLCD_CURSOR_BYTES    2     // SERLCD_COMMAND, then the position

// ============================================================================
// TEXT
// ============================================================================

// What goes out as a character: printable ASCII, less the byte that would
// start a change of setting. Anything else becomes a question mark.
static char lcdSafe(char c) {
    return (c >= ' ' && c <= '~' && c != (char)SERLCD_SETTING) ? c : '?';
}

// A piece of a line being put together. It takes a line's worth and drops
// the rest.
struct LcdText {
    char text[LCD_COLUMNS];
    uint8_t length;
};

static void lcdAdd(LcdText& t, char c) {
    if (t.length < LCD_COLUMNS) t.text[t.length++] = lcdSafe(c);
}

// A string from RAM or flash: one address space on the boards this runs on.
static void lcdAdd(LcdText& t, const char* text) {
    char c;
    while ((c = (char)pgm_read_byte(text++)) != 0) lcdAdd(t, c);
}

static void lcdAddNumber(LcdText& t, uint32_t value) {
    char digits[10];  // a uint32_t has at most ten
    uint8_t n = 0;
    do {
        digits[n++] = (char)('0' + value % 10);
        value /= 10;
    } while (value);
    while (n) lcdAdd(t, digits[--n]);
}

// A line with one of `lefts` at its start and one of `rights` at its end, at
// least a space apart. The candidates are in order of preference, the most
// wanted first; a right-hand piece is given up before a left-hand one is.
// The last of each must be short enough to fit whatever it is put with (an
// empty right-hand piece is).
static void lcdLine(char line[LCD_COLUMNS], const LcdText* lefts, uint8_t numLefts,
                    const LcdText* rights, uint8_t numRights) {
    for (uint8_t r = 0; r < numRights; r++) {
        for (uint8_t l = 0; l < numLefts; l++) {
            const LcdText& left = lefts[l];
            const LcdText& right = rights[r];
            uint8_t gap = right.length ? 1 : 0;
            if (left.length + gap + right.length > LCD_COLUMNS) continue;
            memset(line, ' ', LCD_COLUMNS);
            memcpy(line, left.text, left.length);
            memcpy(line + LCD_COLUMNS - right.length, right.text, right.length);
            return;
        }
    }
}

// ============================================================================
// WHAT IS SHOWN
// ============================================================================

static const char* lcdEffectLabel(uint8_t effect) {
    for (uint8_t i = 0; i < sizeof(fxcModeOptions) / sizeof(fxcModeOptions[0]); i++) {
        FxEnumOption option;
        memcpy_P(&option, &fxcModeOptions[i], sizeof(option));
        if (option.value == effect) return option.label;
    }
    return "?";
}

// Line 1: what the LEDs are showing.
static void lcdModeLine(char line[LCD_COLUMNS]) {
    LcdText left = {};
    LcdText rights[2] = {};  // "cycle", or nothing
#if HAS_FRAME_BUFFER
    if (fxConfig.frameBuffer && fbHostOwned) {
        lcdAdd(left, "Host pixels");
        lcdLine(line, &left, 1, &rights[1], 1);
        return;
    }
#endif
    lcdAdd(left, lcdEffectLabel(fxcCurrentEffect()));
    if (fxConfig.mode == FX_CYCLE) lcdAdd(rights[0], "cycle");
    lcdLine(line, &left, 1, rights, 2);
}

// Line 2, first page: the LEDs the controller is set up for.
static void lcdLedsLine(char line[LCD_COLUMNS]) {
    LcdText left = {};
    uint16_t width = fxConfig.matrixWidth;
    if (width > 1) {
        lcdAddNumber(left, width);
        lcdAdd(left, 'x');
        lcdAddNumber(left, fxConfig.numPixels / width);
        uint8_t layout = fxConfig.matrixLayout;
        if (layout & FX_LAYOUT_MASK) lcdAdd(left, ' ');
        if (layout & FX_LAYOUT_SERPENTINE) lcdAdd(left, 'S');
        if (layout & FX_LAYOUT_VERTICAL_FIRST) lcdAdd(left, 'V');
        if (layout & FX_LAYOUT_ORIGIN_BOTTOM) lcdAdd(left, 'B');
    } else {
        lcdAddNumber(left, fxConfig.numPixels);
        lcdAdd(left, " px");
    }

    // The chip's name, or its first letters where the name does not fit.
    LcdText rights[3] = {};
    switch (fxConfig.ledType) {
        case FXLED_APA102:
            lcdAdd(rights[0], fxcL_apa102);
            lcdAdd(rights[1], "APA");
            break;
        case FXLED_LPD8806:
            lcdAdd(rights[0], fxcL_lpd8806);
            lcdAdd(rights[1], "LPD");
            break;
        default:
            lcdAdd(rights[0], fxcL_ws2812);
            lcdAdd(rights[1], "WS");
            break;
    }
    lcdLine(line, &left, 1, rights, 3);
}

// Line 2, second page: how the frames are going.
static void lcdCountsLine(char line[LCD_COLUMNS]) {
    // "62 fps", or "62fps" where the space is needed for something else.
    LcdText lefts[2] = {};
    lcdAddNumber(lefts[0], fxRuntime.fps);
    lcdAdd(lefts[0], " fps");
    lcdAddNumber(lefts[1], fxRuntime.fps);
    lcdAdd(lefts[1], "fps");

    LcdText rights[3] = {};
    bool streaming = true;
#if HAS_FRAME_BUFFER
    if (fxConfig.frameBuffer) streaming = false;
#endif
    bool hasLoad = false;
#if HAS_LOAD_CONTROL
    // Only a WS2812 frame of the stream driver has a deadline to measure
    // against (platform_teensy.h).
    hasLoad = streaming && fxConfig.ledType == FXLED_WS2812;
#endif
    if (stats.framesCutShort) {
        // Something went wrong since power-up: say so from then on, and keep
        // the load beside it where both fit.
#if HAS_LOAD_CONTROL
        if (hasLoad) {
            lcdAddNumber(rights[0], fxRuntime.load);
            lcdAdd(rights[0], "% ");
        }
#endif
        lcdAdd(rights[0], "cut ");
        lcdAddNumber(rights[0], stats.framesCutShort);
        lcdAdd(rights[1], "cut ");
        lcdAddNumber(rights[1], stats.framesCutShort);
    } else if (hasLoad) {
#if HAS_LOAD_CONTROL
        lcdAdd(rights[0], "load ");
        lcdAddNumber(rights[0], fxRuntime.load);
        lcdAdd(rights[0], '%');
#endif
    } else if (!streaming) {
        lcdAdd(rights[0], "buffer");
    }
    lcdLine(line, lefts, 2, rights, 3);
}

// ============================================================================
// SENDING
// ============================================================================

static char lcdWanted[LCD_ROWS][LCD_COLUMNS];  // the screen as it should be
static char lcdShown[LCD_ROWS][LCD_COLUMNS];   // what the display holds, as far as is known; 0: not known
static bool lcdOwing;            // lcdWanted may differ from lcdShown
static bool lcdStarted;          // the display has had its time to start
static bool lcdCountsPage;       // line 2 shows the counts, not the LEDs
static uint32_t lcdUpMs;         // since power-up, counted until lcdStarted
static uint32_t lcdSinceComposeMs;
static uint32_t lcdSincePageMs;
static uint32_t lcdSinceRepaintMs;

// Send the part of a line that differs from what the display shows: the
// cursor to the first such place, then the characters up to the last. False,
// and nothing sent, if the UART has no room for all of it now.
static bool lcdSendLine(uint8_t row) {
    uint8_t first = 0;
    while (first < LCD_COLUMNS && lcdShown[row][first] == lcdWanted[row][first]) first++;
    if (first == LCD_COLUMNS) return true;
    uint8_t end = LCD_COLUMNS;  // one past the last that differs
    while (lcdShown[row][end - 1] == lcdWanted[row][end - 1]) end--;

    int needed = SERLCD_CURSOR_BYTES + (end - first);
    if (STATUS_LCD_PORT.availableForWrite() < needed) return false;

    uint8_t position = (row ? SERLCD_ROW_2_POSITION : 0) + first;
    STATUS_LCD_PORT.write((uint8_t)SERLCD_COMMAND);
    STATUS_LCD_PORT.write((uint8_t)(SERLCD_SET_CURSOR | position));
    for (uint8_t column = first; column < end; column++) {
        STATUS_LCD_PORT.write((uint8_t)lcdWanted[row][column]);
        lcdShown[row][column] = lcdWanted[row][column];
    }
    return true;
}

static void statusLcdInit() {
    // From here the transmit pin is driven, and idles high as the display
    // expects. Nothing is sent yet: see STATUS_LCD_STARTUP_MS.
    STATUS_LCD_PORT.begin(STATUS_LCD_BAUD);
}

// Called on every pass of loop(), after the frame. Never waits.
static void statusLcdUpdate(uint16_t elapsedMs) {
    if (!lcdStarted) {
        lcdUpMs += elapsedMs;
        if (lcdUpMs < STATUS_LCD_STARTUP_MS) return;
        lcdStarted = true;
        lcdSinceComposeMs = STATUS_LCD_INTERVAL_MS;  // the first screen is due now
    }
    lcdSinceComposeMs += elapsedMs;
    lcdSincePageMs += elapsedMs;
    lcdSinceRepaintMs += elapsedMs;

    if (lcdSincePageMs >= STATUS_LCD_PAGE_MS) {
        lcdSincePageMs = 0;
        lcdCountsPage = !lcdCountsPage;
        lcdSinceComposeMs = STATUS_LCD_INTERVAL_MS;  // show the other page at once
    }
    if (lcdSinceRepaintMs >= STATUS_LCD_REPAINT_MS) {
        lcdSinceRepaintMs = 0;
        memset(lcdShown, 0, sizeof(lcdShown));  // nothing is taken to be there: all of it goes again
        lcdOwing = true;
    }
    if (lcdSinceComposeMs >= STATUS_LCD_INTERVAL_MS) {
        lcdSinceComposeMs = 0;
        lcdModeLine(lcdWanted[0]);
        if (lcdCountsPage) lcdCountsLine(lcdWanted[1]);
        else lcdLedsLine(lcdWanted[1]);
        lcdOwing = true;
    }

    if (!lcdOwing) return;
    for (uint8_t row = 0; row < LCD_ROWS; row++) {
        if (!lcdSendLine(row)) return;  // no room now: the rest stays owed
    }
    lcdOwing = false;
}

#endif // LTP_STREAM_STATUS_LCD_H
