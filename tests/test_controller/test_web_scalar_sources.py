"""The Scalar Sources page says which sources make their values up."""

import re
from unittest.mock import MagicMock

import pytest
import yaml

from ltp_controller.scalar_sources import SCALAR_SOURCE_TYPES, ScalarSourceManager
from ltp_controller.web.app import create_app


def _page(manager):
    controller = MagicMock(sinks=[], sources=[], fleets=[])
    controller._connection_pool = None
    app = create_app(
        controller=controller, router=MagicMock(routes=[]), scalar_source_manager=manager
    )
    return app.test_client().get("/scalar-sources").get_data(as_text=True)


@pytest.mark.parametrize("source_type", sorted(SCALAR_SOURCE_TYPES))
def test_simulated_sources_are_marked(source_type):
    source = SCALAR_SOURCE_TYPES[source_type]()
    assert source.simulated == (source_type != "system_metrics")
    assert source.to_dict()["simulated"] == source.simulated

    manager = ScalarSourceManager()
    manager.add(source)
    page = _page(manager)
    assert (f"Type: {source_type} (simulated)" in page) == source.simulated
    option = re.search(rf'<option value="{source_type}">([^<]*)<', page).group(1)
    assert ("simulated" in option) == source.simulated


def test_save_config_keeps_sources_with_id_and_settings(tmp_path):
    source = SCALAR_SOURCE_TYPES["environment"]()
    source.config.name = "s1"
    source.config.description = "demo"
    source.set_control("sample_rate", 2.0)
    source.set_control("temp_offset", 1.5)
    source.set_control("simulate_motion", False)
    manager = ScalarSourceManager()
    manager.add(source)
    path = tmp_path / "controller.yaml"
    path.write_text("device: {name: x}\n")
    controller = MagicMock(sinks=[], sources=[], fleets=[])
    controller._connection_pool = None
    controller.sink_group_manager.to_config.return_value = []

    app = create_app(
        controller=controller, router=MagicMock(routes=[]), scalar_source_manager=manager
    )
    app.config["config_path"] = str(path)
    assert app.test_client().post("/api/config/save").status_code == 200

    saved = yaml.safe_load(path.read_text())
    assert saved["device"] == {"name": "x"}
    again = ScalarSourceManager()
    again.load_from_config(saved["scalar_sources"])
    (loaded,) = again.all()
    assert loaded.id == source.id
    assert (loaded.name, loaded.config.description) == ("s1", "demo")
    assert loaded.controls.get_values() == source.controls.get_values()
    assert again.to_config() == saved["scalar_sources"]


@pytest.mark.parametrize("source_type", sorted(SCALAR_SOURCE_TYPES))
def test_every_type_survives_the_round_trip(source_type):
    manager = ScalarSourceManager()
    manager.add(SCALAR_SOURCE_TYPES[source_type]())
    again = ScalarSourceManager()
    again.load_from_config(yaml.safe_load(yaml.safe_dump(manager.to_config())))
    assert again.to_config() == manager.to_config()


def test_hand_written_entries_load_and_bad_ones_are_left_out():
    manager = ScalarSourceManager()
    manager.load_from_config(
        [
            {"type": "system_metrics", "name": "Host"},
            {"type": "no-such-type"},
            {"type": "environment", "id": "not-a-uuid"},
            "not a mapping",
        ]
    )
    assert [s.name for s in manager.all()] == ["Host"]
