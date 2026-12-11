"""The controller's start-up and its config file (cli.load_config, cli.main).

A config file the controller cannot make sense of must not end in a
traceback. Either the controller starts (a section left empty, one bad
entry among good ones) or it refuses in one line that says what to fix (a
file that is not YAML, a section of the wrong kind).

main() is run for real up to the point where it would start networking:
run_controller, the part that discovers devices and serves the web
interface, is replaced by a stub that records what main() built.
"""

from pathlib import Path

import pytest

from ltp_controller import cli

EXAMPLE_CONFIG = Path(__file__).parents[2] / "configs" / "controller-example.yaml"

# Every section main() reads, written with nothing under it.
ALL_SECTIONS_EMPTY = """\
device:
web:
discovery:
logging:
location:
routes:
rules:
sequences:
sink_groups:
virtual_sources:
scalar_sources:
"""


@pytest.fixture
def start(monkeypatch, tmp_path):
    """start(text) writes text as controller.yaml and runs main() on it;
    start(path=...) runs it on that file. Returns the exit code and what
    main() handed to run_controller (None if it did not get that far)."""
    built = {}

    async def run_controller(**parts):
        built.update(parts)

    monkeypatch.setattr(cli, "run_controller", run_controller)
    # Not the test run's logging, and not the key files of whoever runs it.
    monkeypatch.setattr(cli, "setup_logging", lambda **_: None)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)

    def run(text: str | None = None, path: Path | None = None):
        built.clear()
        if path is None:
            path = tmp_path / "controller.yaml"
            path.write_text(text)
        monkeypatch.setattr("sys.argv", ["ltp-controller", "--config", str(path)])
        code = cli.main()
        return code, (dict(built) or None)

    return run


# --- files the controller starts with -----------------------------------------


def test_the_example_config_starts(start):
    """It has `routes:` and `rules:` with only comments under them, which
    YAML reads as None; the routes loop then stopped the start with a
    TypeError."""
    code, built = start(path=EXAMPLE_CONFIG)
    assert code == 0
    assert built["router"].routes == []
    assert built["rule_engine"].rules == []
    assert built["config_path"] == str(EXAMPLE_CONFIG)


def test_the_example_config_loads_with_its_empty_sections_as_empty_lists():
    config = cli.load_config(str(EXAMPLE_CONFIG))
    assert config["routes"] == [] and config["rules"] == []
    assert isinstance(config["web"], dict) and isinstance(config["device"], dict)


def test_every_section_left_empty_starts(start):
    code, built = start(ALL_SECTIONS_EMPTY)
    assert code == 0
    assert built["router"].routes == [] and built["rule_engine"].rules == []
    assert built["rule_engine"].location is None
    assert (built["web_host"], built["web_port"]) == ("127.0.0.1", 8080)  # the defaults


@pytest.mark.parametrize("key", [*cli.CONFIG_MAPPINGS, *cli.CONFIG_LISTS, "location"])
def test_any_one_section_left_empty_starts(start, key):
    code, built = start(f"{key}:\n")
    assert code == 0 and built is not None


@pytest.mark.parametrize(
    "text",
    [
        "routes: {}\n",
        "rules: {}\n",
        "sequences: ''\n",
        "web: []\n",
        "logging: ''\n",
        "web:\n  tls: []\n",
    ],
)
def test_a_section_written_as_empty_in_the_other_kind_starts(start, text):
    code, built = start(text)
    assert code == 0 and built is not None


def test_empty_sections_inside_web_start(start):
    code, built = start("web:\n  auth:\n  tls:\n")
    assert code == 0 and built is not None


def test_an_empty_file_and_a_file_of_comments_start(start):
    assert start("")[0] == 0
    assert start("# nothing set yet\n")[0] == 0


def test_sections_the_controller_does_not_read_are_left_alone(start):
    code, built = start("persistence:\nnotes: [1, 2]\nanything: yes\n")
    assert code == 0 and built is not None


def test_a_file_with_content_loads_as_before(start):
    code, built = start("""\
device:
  description: Hall controller
web:
  port: 8123
location:
  latitude: 40.0
  longitude: 0.0
rules:
  - id: porch
    name: Porch
    trigger: {type: time_window, from: "18:00", to: "23:30"}
    actions: [{type: enable_route, target_id: hall}]
routes:
  - {name: Hall strip, source: src-1, sink: sink-1}
virtual_sources:
  - {type: breathe, name: Breathe}
""")
    assert code == 0
    assert built["web_port"] == 8123
    assert built["rule_engine"].location == (40.0, 0.0)
    assert [rule.name for rule in built["rule_engine"].rules] == ["Porch"]
    assert [route.name for route in built["router"].routes] == ["Hall strip"]
    assert [source.name for source in built["virtual_source_manager"].sources] == ["Breathe"]


# --- one bad entry among good ones --------------------------------------------------

BAD_ENTRIES = '"a", 3, [1], {}'


@pytest.mark.parametrize("key", cli.CONFIG_LISTS)
def test_entries_that_cannot_be_read_do_not_stop_the_start(start, key):
    code, built = start(f"{key}: [{BAD_ENTRIES}]\n")
    assert code == 0 and built is not None


def test_the_good_entries_beside_a_bad_one_are_loaded(start):
    code, built = start(f"""\
routes: [{BAD_ENTRIES}, {{name: Hall strip, source: src-1, sink: sink-1}}]
virtual_sources: [{BAD_ENTRIES}, {{type: breathe, name: Breathe}}, {{type: breathe, name: Bad, output_dimensions: nine}}]
rules:
  - "a"
  - id: porch
    name: Porch
    trigger: {{type: time_window, from: "18:00", to: "23:30"}}
    actions: [{{type: enable_route, target_id: hall}}]
""")
    assert code == 0
    assert [route.name for route in built["router"].routes] == ["Hall strip"]
    assert [source.name for source in built["virtual_source_manager"].sources] == ["Breathe"]
    assert [rule.name for rule in built["rule_engine"].rules] == ["Porch"]


# --- files the controller refuses, in one line ----------------------------------------

REFUSED = [
    ("routes: yes\n", "'routes' must be a list, not bool"),
    ("routes: Hall strip\n", "'routes' must be a list, not str"),
    ("rules:\n  porch: {name: Porch}\n", "'rules' must be a list, not dict"),
    ("sequences: 3\n", "'sequences' must be a list, not int"),
    ("routes: no\n", "'routes' must be a list, not bool"),
    ("virtual_sources: 0\n", "'virtual_sources' must be a list, not int"),
    ("web:\n  - port: 8080\n", "'web' must be a mapping, not list"),
    ("device: hall\n", "'device' must be a mapping, not str"),
    ("logging: debug\n", "'logging' must be a mapping, not str"),
    ("discovery: 10\n", "'discovery' must be a mapping, not int"),
    ("web:\n  auth: on\n", "'web.auth' must be a mapping, not bool"),
    ("web:\n  tls: [auto]\n", "'web.tls' must be a mapping, not list"),
    ("- routes\n- rules\n", "must hold sections"),
    ("just some words\n", "must hold sections"),
    ("routes: [unclosed\n", "is not valid YAML"),
    ("device:\n\tname: tabbed\n", "is not valid YAML"),
]


@pytest.mark.parametrize("text, words", REFUSED)
def test_a_file_that_is_wrong_is_refused_in_one_line(start, capsys, text, words):
    code, built = start(text)
    assert code == 1
    assert built is None  # nothing was started
    said = capsys.readouterr().err
    assert said.startswith("Error: ") and words in said
    assert "Traceback" not in said


@pytest.mark.parametrize("text, words", REFUSED)
def test_load_config_raises_config_error_for_it(tmp_path, text, words):
    path = tmp_path / "controller.yaml"
    path.write_text(text)
    with pytest.raises(cli.ConfigError, match=words.replace("(", r"\(")):
        cli.load_config(str(path))


def test_a_config_that_cannot_be_opened_is_refused_in_one_line(start, capsys, tmp_path):
    folder = tmp_path / "controller.d"
    folder.mkdir()
    code, built = start(path=folder)  # it is there, and it is not a file
    assert code == 1 and built is None
    assert capsys.readouterr().err.startswith("Error: ")


def test_a_config_that_is_not_there_is_refused_as_before(start, capsys, tmp_path):
    code, built = start(path=tmp_path / "missing.yaml")
    assert code == 1 and built is None
    assert "Config file not found" in capsys.readouterr().err


def test_a_wrong_location_is_ignored_with_a_warning_not_refused(start, caplog):
    code, built = start("location: {latitude: 140, longitude: 0}\n")
    assert code == 0
    assert built["rule_engine"].location is None
    assert "Ignoring 'location'" in caplog.text
