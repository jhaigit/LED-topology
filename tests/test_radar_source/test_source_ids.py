"""The hardware sources keep their id over restarts: the controller's rules
and routes hold them by it."""

import socket
from unittest.mock import MagicMock

import pytest

from ltp_radar_source.source import create_radar_source

RADAR = "AA:BB:CC:DD:EE:FF"


def _radar_id(**kw):
    return create_radar_source(connect=False, **kw).config.device_id


def test_a_pinned_radar_is_known_by_its_address(monkeypatch):
    first = _radar_id(address=RADAR)
    assert first.version == 5  # what the controller takes for an id that lasts
    monkeypatch.setattr(socket, "gethostname", lambda: "another-host")
    assert _radar_id(address=RADAR.lower(), name="Hall", mode="gates") == first
    assert _radar_id(address="AA:BB:CC:DD:EE:00") != first


def test_a_radar_found_by_name_is_known_by_host_and_source_name(monkeypatch):
    first = _radar_id()
    assert first.version == 5 and _radar_id() == first
    assert _radar_id(name="Hall") != first
    monkeypatch.setattr(socket, "gethostname", lambda: "another-host")
    assert _radar_id() != first


def test_a_thermal_camera_is_known_by_where_it_is_connected(monkeypatch):
    pytest.importorskip("smbus2")
    from ltp_thermal_source import source as thermal
    from ltp_thermal_source.source import create_thermal_source

    # No I2C: on a Pi this would talk to whatever is at these addresses.
    monkeypatch.setattr(thermal, "AMG8833", MagicMock())

    def camera_id(**kw):
        return create_thermal_source(**kw).config.device_id

    first = camera_id()
    assert first.version == 5 and camera_id(name="Hall", palette="heat") == first
    assert camera_id(bus=0) != first and camera_id(address=0x68) != first
    monkeypatch.setattr(socket, "gethostname", lambda: "another-host")
    assert camera_id() != first
