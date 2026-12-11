"""The config files of the sink, the source and the serial sink.

The same two rules as for the controller (tests/test_controller/
test_cli_config.py): a section left empty is just empty, and a file that is
wrong is refused by the program in one line, with no traceback. These
programs' loaders used to stop on an empty section, or an empty file, with
a TypeError.

main() is only ever called here with a file it must refuse: a good one
would start the program.
"""

from pathlib import Path

import pytest
import yaml

import ltp_serial_sink.cli as serial_sink_cli
import ltp_sink.cli as sink_cli
import ltp_source.cli as source_cli
from ltp_serial_sink.fleet import load_fleet_config

CONFIGS = Path(__file__).parents[1] / "configs"

# Each program with the sections its loader reads.
PROGRAMS = {
    "sink": (sink_cli, (*sink_cli.CONFIG_MAPPINGS, *sink_cli.CONFIG_LISTS)),
    "source": (source_cli, (*source_cli.CONFIG_MAPPINGS, *source_cli.CONFIG_LISTS, "pattern")),
    "serial sink": (serial_sink_cli, serial_sink_cli.CONFIG_MAPPINGS),
}
EVERY_SECTION = [(name, key) for name, (_, keys) in PROGRAMS.items() for key in keys]


def write(tmp_path, text: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(text)
    return path


def settings(config) -> dict:
    """What a loaded config says, without the device id: one is made up at
    each load when the file gives none."""
    return {k: v for k, v in config.model_dump().items() if k != "device_id"}


# --- files the loaders take ---------------------------------------------------


@pytest.mark.parametrize("name", PROGRAMS)
def test_an_empty_file_gives_the_defaults(tmp_path, name):
    cli = PROGRAMS[name][0]
    defaults = settings(cli.load_config(write(tmp_path, "")))
    assert settings(cli.load_config(write(tmp_path, "# nothing set yet\n"))) == defaults


@pytest.mark.parametrize("name, key", EVERY_SECTION)
def test_a_section_left_empty_is_as_if_it_were_not_there(tmp_path, name, key):
    cli = PROGRAMS[name][0]
    defaults = settings(cli.load_config(write(tmp_path, "")))
    assert settings(cli.load_config(write(tmp_path, f"{key}:\n"))) == defaults


@pytest.mark.parametrize("name", PROGRAMS)
def test_every_section_left_empty_at_once(tmp_path, name):
    cli, keys = PROGRAMS[name]
    defaults = settings(cli.load_config(write(tmp_path, "")))
    text = "".join(f"{key}:\n" for key in keys)
    assert settings(cli.load_config(write(tmp_path, text))) == defaults


def test_the_example_files_load():
    sink = sink_cli.load_config(CONFIGS / "sink-example.yaml")
    source = source_cli.load_config(CONFIGS / "source-example.yaml")
    example = yaml.safe_load((CONFIGS / "sink-example.yaml").read_text())
    assert sink.name == example["device"]["name"]
    assert (
        source.name
        == yaml.safe_load((CONFIGS / "source-example.yaml").read_text())["device"]["name"]
    )


def test_what_is_set_is_still_read(tmp_path):
    sink = sink_cli.load_config(
        write(tmp_path, "device: {name: Shelf}\ndisplay: {pixels: 30}\nnetwork:\nrenderer:\n")
    )
    assert (sink.name, sink.pixels) == ("Shelf", 30)
    source = source_cli.load_config(
        write(
            tmp_path, "device: {name: Rainbow}\noutputs: [{dimensions: [12]}]\npattern: rainbow\n"
        )
    )
    assert (source.name, source.dimensions, source.pattern) == ("Rainbow", [12], "rainbow")
    source = source_cli.load_config(write(tmp_path, "output: {dimensions: [8]}\noutputs:\n"))
    assert source.dimensions == [8]
    serial = serial_sink_cli.load_config(
        write(tmp_path, "device: {name: Strip}\nserial: {port: /dev/ttyUSB7}\nauth:\n")
    )
    assert (serial.name, serial.port) == ("Strip", "/dev/ttyUSB7")


# --- the serial sink's fleet file ------------------------------------------------


def test_the_fleet_example_loads():
    document = yaml.safe_load((CONFIGS / "serial-fleet-example.yaml").read_text())
    before = repr(document)
    assert load_fleet_config(document) is not None
    assert repr(document) == before  # the caller's document is not changed


@pytest.mark.parametrize(
    "document",
    [
        {"fleet": {"scan": None, "devices": None, "enroll": None}},
        {"scan": None, "devices": None, "enroll": None},
        {"fleet": None},
        {"fleet": {}},
        {"devices": []},
    ],
)
def test_fleet_sections_left_empty_give_the_defaults(document):
    assert load_fleet_config(document) == load_fleet_config({})


def test_a_fleet_section_of_the_wrong_kind_is_refused_by_name():
    with pytest.raises(ValueError, match=r"'fleet\.devices' must be a list"):
        load_fleet_config({"fleet": {"devices": {"port": "/dev/ttyUSB0"}}})
    with pytest.raises(ValueError, match=r"'fleet\.scan' must be a mapping"):
        load_fleet_config({"scan": ["/dev/ttyUSB*"]})


# --- files the programs refuse, in one line ---------------------------------------------

REFUSED = [
    ("sink", "device: Shelf\n", "'device' must be a mapping"),
    ("sink", "display:\n  - pixels: 30\n", "'display' must be a mapping"),
    ("sink", "inputs: button\n", "'inputs' must be a list"),
    ("sink", "display: {pixels: many}\n", "pixels"),  # a value the sink cannot take
    ("sink", "display: {color_format: purple}\n", "PURPLE"),
    ("sink", "- device\n", "must hold sections"),
    ("sink", "device: [unclosed\n", "is not valid YAML"),
    ("source", "device: Rainbow\n", "'device' must be a mapping"),
    ("source", "outputs: 12\n", "'outputs' must be a list"),
    ("source", "outputs: [12]\n", "'outputs' must be a list of mappings"),
    ("source", "network: 5000\n", "'network' must be a mapping"),
    ("source", "just words\n", "must hold sections"),
    ("serial sink", "serial: /dev/ttyUSB0\n", "'serial' must be a mapping"),
    ("serial sink", "auth: on\n", "'auth' must be a mapping"),
    ("serial sink", "device: {id: not-a-uuid}\n", "UUID"),
    ("serial sink", "- serial\n", "must hold sections"),
    ("serial sink", "devices: {port: /dev/ttyUSB0}\n", "'fleet.devices' must be a list"),
    ("serial sink", "fleet:\n  scan: [/dev/ttyUSB*]\n", "'fleet.scan' must be a mapping"),
]


@pytest.mark.parametrize("name, text, words", REFUSED)
def test_a_file_that_is_wrong_is_refused_in_one_line(
    monkeypatch, capsys, tmp_path, name, text, words
):
    cli = PROGRAMS[name][0]
    path = write(tmp_path, text)
    monkeypatch.setattr("sys.argv", [name, "--config", str(path)])
    assert cli.main() == 1
    said = capsys.readouterr().err
    assert said.startswith(f"Error: {path}: ") and words in said
    assert "Traceback" not in said


@pytest.mark.parametrize("name", PROGRAMS)
def test_a_file_that_is_not_there_is_refused_as_before(monkeypatch, capsys, tmp_path, name):
    cli = PROGRAMS[name][0]
    monkeypatch.setattr("sys.argv", [name, "--config", str(tmp_path / "missing.yaml")])
    assert cli.main() == 1
    assert "Config file not found" in capsys.readouterr().err
