"""System audio: what the host is playing, recorded by parec or pw-record.

The tools are stand-ins here, small scripts on a PATH of their own, so that
no sound server is needed. Each writes down how it was called.
"""

import asyncio
import stat
import sys
import time
from types import SimpleNamespace

import numpy as np
import pytest

from ltp_media_source.inputs import system_audio
from ltp_media_source.inputs.system_audio import SystemAudioInput, create_system_audio_input
from ltp_media_source.shared_context import SharedMediaContext
from ltp_media_source.source_group import MediaSourceGroup, SourceDefinition, SourceGroupConfig

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")

# Records a steady 0.5, in pieces that do not end on a whole sample.
PLAYS = """
import struct
data = struct.pack("<2f", 0.5, 0.5) * 441
while True:
    for part in (data[:1001], data[1001:]):
        sys.stdout.buffer.write(part); sys.stdout.buffer.flush()
    time.sleep(0.01)
"""
PLAYS_BRIEFLY = """
import struct
sys.stdout.buffer.write(struct.pack("<2f", 0.5, 0.5) * 441); sys.stdout.buffer.flush()
"""
HANGS = "time.sleep(60)"


def fails(message):
    return f"sys.stderr.write({message!r}); sys.exit(1)"


class Context:
    def __init__(self):
        self.written = []

    def write_audio_samples(self, samples):
        self.written.append(samples)


@pytest.fixture
def tools(tmp_path, monkeypatch):
    """tools(parec=body, ...) puts stand-ins on the PATH; tools.calls()."""
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(system_audio, "START_TIMEOUT_S", 1.0)
    monkeypatch.setattr(system_audio, "RESTART_DELAY_S", 0.05)
    log = tmp_path / "calls"

    def install(raw_option=True, **bodies):
        for name, body in bodies.items():
            path = tmp_path / name.replace("_", "-")
            usage = "--raw" if raw_option else "no such thing"
            path.write_text(
                f"#!{sys.executable}\nimport sys, time\n"
                f"if '--help' in sys.argv: print({usage!r}); sys.exit()\n"
                f"open({str(log)!r}, 'a').write({path.name!r} + ' ' + ' '.join(sys.argv[1:]) + '\\n')\n"
                f"{body}\n")
            path.chmod(path.stat().st_mode | stat.S_IEXEC)

    install.calls = lambda: log.read_text().splitlines() if log.exists() else []
    return install


@pytest.fixture
def opened():
    inputs = []

    def open_(**kwargs):
        audio = SystemAudioInput(**kwargs)
        context = Context()
        audio.set_shared_context(context)
        inputs.append(audio)
        audio.open()
        return audio, context

    yield open_
    for audio in inputs:
        audio.close()


def until(condition, what, timeout=5.0):
    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, f"never happened: {what}"
        time.sleep(0.01)


def test_samples_arrive_whole(tools, opened):
    tools(parec=PLAYS)
    audio, context = opened()
    until(lambda: audio.read_frame() or sum(map(len, context.written)) > 2000, "samples")
    samples = np.concatenate(context.written)
    assert samples.dtype == np.float32 and samples.shape[1] == 2
    assert np.all(samples == 0.5)


def test_the_default_output_is_recorded(tools, opened):
    tools(parec=PLAYS, pw_record=PLAYS)
    opened(sample_rate=32000)
    (call,) = tools.calls()
    assert call.startswith("parec ")
    assert "--device=@DEFAULT_MONITOR@" in call and "--rate=32000" in call


@pytest.mark.parametrize("device", ["hdmi", "hdmi.monitor"])
def test_a_named_output(tools, opened, device):
    tools(parec=PLAYS)
    opened(device=device)
    assert "--device=hdmi.monitor " in tools.calls()[0]


def test_pw_record_takes_over_without_parec(tools, opened):
    tools(pw_record=PLAYS)
    opened(device="hdmi")
    (call,) = tools.calls()
    assert call.startswith("pw-record ") and "--target=hdmi" in call
    assert "stream.capture.sink=true" in call


def test_pw_record_takes_over_when_parec_cannot_connect(tools, opened):
    tools(parec=fails("Connection failure: Connection refused"), pw_record=PLAYS)
    opened()
    assert [c.split()[0] for c in tools.calls()] == ["parec", "pw-record"]


def test_an_unknown_output_is_an_error(tools, opened):
    # pw-record would take the name and record nothing.
    tools(parec=fails("Stream error: No such entity"), pw_record=PLAYS)
    with pytest.raises(RuntimeError, match="No audio output named 'hdmi'"):
        opened(device="hdmi")


def test_no_sound_server_is_an_error_that_says_so(tools, opened):
    tools(parec=fails("Connection failure: Connection refused"))
    with pytest.raises(RuntimeError, match="session.*Connection refused"):
        opened()


@pytest.mark.parametrize("bodies", [{}, {"pw_record": PLAYS, "raw_option": False}])
def test_no_usable_tool_names_the_packages(tools, opened, bodies):
    tools(**bodies)
    with pytest.raises(RuntimeError, match="pulseaudio-utils"):
        opened()


def test_no_samples_become_silence(tools, opened):
    # Or the LEDs would stand still on the last sound.
    tools(parec=HANGS)
    audio, context = opened()
    until(lambda: audio.read_frame() or context.written, "silence")
    assert np.all(context.written[0] == 0) and context.written[0].shape[1] == 2


def test_the_tool_is_started_again_when_it_ends(tools, opened):
    tools(parec=PLAYS_BRIEFLY)
    audio, context = opened()
    until(lambda: len(tools.calls()) >= 3, "another start")


def test_close_ends_the_tool(tools, opened):
    tools(parec=PLAYS)
    audio, _ = opened()
    process, thread = audio._process, audio._thread
    audio.close()
    assert process.returncode is not None and not thread.is_alive()


def test_audio_nobody_reads_is_dropped(tools, opened, monkeypatch):
    monkeypatch.setattr(system_audio, "MAX_BACKLOG_S", 0.05)
    tools(parec=PLAYS)
    audio, context = opened()
    time.sleep(0.5)
    audio.read_frame()
    assert 0 < sum(map(len, context.written)) < 0.2 * 44100


def test_other_platforms_need_a_device(monkeypatch):
    monkeypatch.setattr(system_audio.sys, "platform", "darwin")
    with pytest.raises(RuntimeError, match="BlackHole"):
        create_system_audio_input()


def test_the_source_group_makes_one():
    group = MediaSourceGroup(SourceGroupConfig(input_type="system_audio", input_device="hdmi"))
    audio = group._create_input()
    assert isinstance(audio, SystemAudioInput) and audio._device == "hdmi"


def test_playing_what_is_captured_is_refused():
    group = MediaSourceGroup(SourceGroupConfig(input_type="system_audio", audio_output=True))
    with pytest.raises(ValueError, match="capture that again"):
        group._create_input()


def test_the_analyzer_goes_by_the_rate_the_input_really_has():
    """A microphone that does not do 44.1 kHz falls back to its own rate when
    it is opened. The analyzer kept the configured one, and at 48 kHz every
    frequency was 9 % off."""

    class Microphone(SimpleNamespace):
        sample_rate = 44100

        def open(self):
            self.sample_rate = 48000

        def close(self):
            pass

    group = MediaSourceGroup(SourceGroupConfig(input_type="microphone"))

    async def go():
        group._context = SharedMediaContext(
            Microphone(path=None, loop=False, speed=1.0, position=0.0), audio_sample_rate=44100)
        await group._context.start()
        source = group._create_audio_visualizer_source(
            SourceDefinition(name="s", type="audio_visualizer", dimensions=[60]))
        assert source._analyzer.sample_rate == 48000
        assert group._context.audio_buffer.sample_rate == 48000

    asyncio.run(go())
