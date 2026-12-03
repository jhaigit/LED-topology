"""The rule that keeps the no-buffer firmware apart from the older sketches.

Decided by the owner on 2026-12-02: "no LED builds need to have a no-buffer
mode [except] new special variants, such as the latest Teensy 4.0 matrix.
There can be such special variants for other processors, but those are
separate from old set (ring, dual, pwm, etc.)."

So a sketch under arduino/ either is a special variant, listed here, or has
nothing of the no-buffer firmware in it: it does not use the pattern engine
that calculates pixels while the frame is sent, does not tell the host that
it takes no pixel data, and does not have the serial parser skip pixel
frames. A new no-buffer firmware, for whatever processor, is a new sketch
added to SPECIAL_VARIANTS; one of the older sketches growing such a mode
fails here.

Nothing is compiled: the sources are read.
"""

import re

import pytest

from .fx_host import ROOT

ARDUINO = ROOT / "arduino"

# The sketches that work without a frame buffer. ltp_stream_serial is the
# firmware of the Teensy 4.0 matrix and also builds for the ATmega328P and
# the Teensy 3.2; ltp_stream_esp32 is the same for the ESP32 family.
SPECIAL_VARIANTS = {"ltp_stream_serial", "ltp_stream_esp32"}

# The sketches that existed when the rule was decided: the "old set". Named
# one by one so that moving one of them into SPECIAL_VARIANTS, which would
# pass the scan below, is caught as well.
OLD_SET = {
    "ltp_328p_dual",
    "ltp_328p_pwm",
    "ltp_apa102_strip",
    "ltp_esp32_ring",
    "ltp_esp32c3_oled",
    "ltp_octo_v2",
    "ltp_serial_v2",
}

# What marks a sketch as no-buffer firmware, and what each mark is.
NO_BUFFER_MARKS = {
    "the pattern engine LtpStreamFx": re.compile(r"ltp_fx|LtpStreamFx"),
    "the capability that says no pixel data is taken": re.compile(r"NO_PIXEL_INPUT|pixel_input"),
    "the serial parser set to skip pixel frames": re.compile(r"setSkipOversize"),
}
ENGINE_MARK = "the pattern engine LtpStreamFx"

SOURCE_SUFFIXES = {".ino", ".h", ".hpp", ".c", ".cpp"}
SOURCE_NAMES = {"Makefile"}
# Build output holds copies of the sources, and of the libraries a sketch
# was linked with; the simulator's packages are not firmware.
GENERATED_DIRS = {"build", "node_modules"}


def sketches():
    """Names of the sketch directories: arduino/<name>/<name>.ino."""
    return sorted(d.name for d in ARDUINO.iterdir() if (d / f"{d.name}.ino").is_file())


def sources(sketch):
    for path in sorted((ARDUINO / sketch).rglob("*")):
        if GENERATED_DIRS.intersection(path.relative_to(ARDUINO).parts):
            continue
        if path.is_file() and (path.suffix in SOURCE_SUFFIXES or path.name in SOURCE_NAMES):
            yield path


def marks_found(sketch):
    """{mark: [files that carry it]} for one sketch."""
    found = {}
    for path in sources(sketch):
        text = path.read_text(errors="replace")
        for mark, pattern in NO_BUFFER_MARKS.items():
            if pattern.search(text):
                found.setdefault(mark, []).append(str(path.relative_to(ARDUINO)))
    return found


def test_the_scan_sees_the_sketches():
    names = set(sketches())
    assert OLD_SET <= names, f"old sketches gone or renamed: {sorted(OLD_SET - names)}"
    assert SPECIAL_VARIANTS <= names, f"special variants gone: {sorted(SPECIAL_VARIANTS - names)}"
    for name in names:
        assert any(sources(name)), f"{name}: no source files found"


def test_old_set_is_not_a_special_variant():
    assert not OLD_SET & SPECIAL_VARIANTS


@pytest.mark.parametrize("sketch", [s for s in sketches() if s not in SPECIAL_VARIANTS])
def test_no_buffer_code_only_in_special_variants(sketch):
    found = marks_found(sketch)
    assert not found, (
        f"{sketch} is not a special variant but carries "
        + "; ".join(f"{mark} ({', '.join(files)})" for mark, files in found.items())
    )


@pytest.mark.parametrize("sketch", sorted(SPECIAL_VARIANTS))
def test_special_variant_is_no_buffer_firmware(sketch):
    # Keeps the list honest: a sketch stays on it only while it is built on
    # the engine that needs no frame buffer.
    assert ENGINE_MARK in marks_found(sketch)
