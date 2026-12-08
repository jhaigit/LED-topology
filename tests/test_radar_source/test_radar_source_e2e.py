"""The radar source as a whole: the real ltp_source.Source with the 'ld2410'
pattern, asked for its capabilities and subscribed to over its control port,
pixels received over UDP. Reports are injected (connect=False), not radioed."""

import asyncio

import numpy as np

from libltp import MessageType, capability_request, control_set, subscribe
from libltp.transport import ControlClient, DataReceiver
from ltp_radar_source import ld2410
from ltp_radar_source.cli import parse_args
from ltp_radar_source.source import RadarPattern, create_radar_source


async def test_source_streams_radar_picture(monkeypatch):
    # No mDNS in a test: keep the advertiser off the network.
    import ltp_source.source as src_mod

    class NoAdvertiser:
        def __init__(self, *a, **k):
            pass

        async def start(self):
            pass

        async def stop(self):
            pass

    monkeypatch.setattr(src_mod, "SourceAdvertiser", NoAdvertiser)

    source = create_radar_source(dimensions=[30], rate=50, mode="presence", connect=False)
    pattern = source._pattern
    assert isinstance(pattern, RadarPattern)
    await source.start()

    frames: list[np.ndarray] = []
    rx = DataReceiver(host="127.0.0.1")
    rx.handler = lambda pkt: frames.append(np.frombuffer(pkt.pixel_data, np.uint8).reshape(-1, 3))
    await rx.start()
    client = ControlClient("127.0.0.1", source.control_port)
    await client.connect()
    try:
        cap = await client.request(capability_request(1))
        assert cap.type == MessageType.CAPABILITY_RESPONSE
        control_ids = {c["id"] for c in cap.data["device"]["controls"]}
        assert {"mode", "max_range_m", "moving_color", "fade", "near_m", "far_m"} <= control_ids
        assert [(i["name"], i["value"]) for i in cap.data["device"]["inputs"]] == [
            ("presence", False), ("moving", False), ("still", False),
            ("zone", "none"), ("distance", 0),
        ]

        await client.request(control_set(2, {"moving_color": "#00FF00", "fade": 0.0}))
        sub = await client.request(
            subscribe(3, [30], callback_host="127.0.0.1", callback_port=rx.actual_port)
        )
        assert sub.data["status"] == "ok"

        await asyncio.sleep(0.2)
        assert frames and not frames[-1].any()  # nobody there yet

        moving = ld2410.RadarReport(ld2410.STATE_MOVING, 100, 80, 0, 0, 100)
        for _ in range(25):
            pattern.on_report(moving)
            await asyncio.sleep(0.02)
        last = frames[-1]
        assert last.shape == (30, 3)
        assert (last[:, 1] > 250).all() and not last[:, [0, 2]].any()  # green, set by control
    finally:
        await client.close()
        await rx.stop()
        await source.stop()
        pattern.close()


def test_cli_parses_matrix_and_password():
    a = parse_args(["-d", "16x8", "--mode", "gates", "--password", "Abc123", "-a", "AA:BB:CC:DD:EE:FF"])
    assert a.dimensions == [16, 8] and a.mode == "gates" and a.password == "Abc123"
    assert parse_args([]).dimensions == [60]
