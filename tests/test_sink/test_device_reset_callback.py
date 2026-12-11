"""A device that restarts sends HELLO unasked, and LtpDevice calls the reset
callback. The serial sink's callback asks the device for its controls again,
and the answers are read by LtpDevice's reader thread - so the callback must
not run on that thread. When it did, every question timed out and the sink
carried on with two made-up controls (brightness, auto_show) in place of the
device's own, among them frame_buffer.
"""

import threading

from ltp_serial_cli.device import LtpDevice
from ltp_serial_cli.protocol import CMD_HELLO, LtpPacket


def _hello():
    # protocol 2.0, firmware 1.2, flags, one strip of 256 RGB pixels, no capabilities.
    return LtpPacket(cmd=CMD_HELLO, payload=bytes([2, 0, 0x12, 0, 1, 0x00, 0x01, 0, 0, 0]))


def test_the_reset_callback_does_not_hold_up_the_reader():
    device = LtpDevice("/dev/fake")
    device._connected_once = True
    released = threading.Event()
    ran_on = []

    def callback():
        ran_on.append(threading.current_thread())
        released.wait(5)  # as if waiting for the device's answers

    device.set_reset_callback(callback)
    device._handle_packet(_hello())  # returns at once: the reader reads on
    assert not released.is_set()
    released.set()
    for thread in threading.enumerate():
        if thread.name == "ltp-device-reset":
            thread.join(5)
    assert ran_on and ran_on[0] is not threading.current_thread()


def test_a_failing_callback_is_logged_not_raised(caplog):
    device = LtpDevice("/dev/fake")
    device._connected_once = True
    done = threading.Event()

    def callback():
        done.set()
        raise RuntimeError("boom")

    device.set_reset_callback(callback)
    device._handle_packet(_hello())
    assert done.wait(5)
    for thread in threading.enumerate():
        if thread.name == "ltp-device-reset":
            thread.join(5)
    assert "Reset callback error: boom" in caplog.text
