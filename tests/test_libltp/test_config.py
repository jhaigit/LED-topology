"""libltp.config: reading a program's YAML config file.

A section left empty is empty, not None; a file that is wrong is refused
with a ConfigError that says what to fix."""

import pytest

from libltp.config import ConfigError, load_yaml_config, settle_sections

MAPPINGS = ("device", "web")
LISTS = ("routes", "rules")


def load(tmp_path, text, **kw):
    path = tmp_path / "config.yaml"
    path.write_text(text)
    kw.setdefault("mappings", MAPPINGS)
    kw.setdefault("lists", LISTS)
    return load_yaml_config(path, **kw)


def test_a_section_with_nothing_under_it_is_empty_not_none(tmp_path):
    # As an example file has it: the key, then only comments.
    config = load(tmp_path, "device:\nroutes:\n  # - name: Kitchen\nrules:\n")
    assert config == {"device": {}, "routes": [], "rules": []}


@pytest.mark.parametrize("empty", ["", "[]", "{}", "''", "~", "null"])
def test_empty_however_it_is_written(tmp_path, empty):
    config = load(tmp_path, f"device: {empty}\nroutes: {empty}\n")
    assert config == {"device": {}, "routes": []}


def test_sections_that_are_not_there_stay_absent(tmp_path):
    assert load(tmp_path, "device: {name: hall}\n") == {"device": {"name": "hall"}}


def test_sections_with_content_are_returned_as_written(tmp_path):
    text = "device: {name: hall}\nroutes:\n  - {name: a}\n  - {name: b}\nother: [1, 2]\n"
    assert load(tmp_path, text) == {
        "device": {"name": "hall"},
        "routes": [{"name": "a"}, {"name": "b"}],
        "other": [1, 2],
    }


def test_sections_not_named_are_left_as_they_were_read(tmp_path):
    assert load(tmp_path, "persistence:\nnotes: yes\n") == {"persistence": None, "notes": True}


def test_an_empty_file_and_a_file_of_comments_are_an_empty_configuration(tmp_path):
    assert load(tmp_path, "") == {}
    assert load(tmp_path, "# nothing set yet\n") == {}


def test_sections_inside_a_section(tmp_path):
    nested = {"web": ("auth", "tls")}
    config = load(tmp_path, "web:\n  port: 8080\n  auth:\n  tls: []\n", nested=nested)
    assert config == {"web": {"port": 8080, "auth": {}, "tls": {}}}
    assert load(tmp_path, "web:\n", nested=nested) == {"web": {}}  # the outer one empty
    assert load(tmp_path, "device: {}\n", nested=nested) == {"device": {}}  # or not there
    with pytest.raises(ConfigError, match=r"'web\.auth' must be a mapping, not bool \(True\)"):
        load(tmp_path, "web:\n  auth: on\n", nested=nested)


REFUSED = [
    ("routes: yes\n", r"'routes' must be a list, not bool \(True\)"),
    ("routes: no\n", r"'routes' must be a list, not bool \(False\)"),
    ("routes: 0\n", r"'routes' must be a list, not int \(0\)"),
    ("routes: Kitchen\n", r"'routes' must be a list, not str \('Kitchen'\)"),
    ("rules:\n  porch: {name: Porch}\n", "'rules' must be a list, not dict"),
    ("device: hall\n", r"'device' must be a mapping, not str \('hall'\)"),
    ("web:\n  - port: 8080\n", "'web' must be a mapping, not list"),
    ("- routes\n- rules\n", "must hold sections .* not list"),
    ("just some words\n", "must hold sections .* not str"),
    ("42\n", "must hold sections .* not int"),
    ("routes: [unclosed\n", "is not valid YAML"),
    ("device:\n\tname: tabbed\n", "is not valid YAML"),
]


@pytest.mark.parametrize("text, words", REFUSED)
def test_a_file_that_is_wrong_is_refused_with_what_to_fix(tmp_path, text, words):
    with pytest.raises(ConfigError, match=words) as refused:
        load(tmp_path, text)
    message = str(refused.value)
    assert "config.yaml" in message or "'" in message  # names the file or the key


def test_a_file_that_cannot_be_read_raises_oserror(tmp_path):
    with pytest.raises(OSError):
        load_yaml_config(tmp_path / "missing.yaml")
    with pytest.raises(OSError):
        load_yaml_config(tmp_path)  # a folder


def test_config_error_is_a_value_error():
    assert issubclass(ConfigError, ValueError)


def test_settle_sections_changes_its_holder_and_nothing_else():
    holder = {"scan": None, "devices": None, "enroll": {"mode": "auto"}, "other": None}
    settle_sections(holder, mappings=("scan", "enroll", "absent"), lists=("devices",))
    assert holder == {"scan": {}, "devices": [], "enroll": {"mode": "auto"}, "other": None}
    with pytest.raises(ConfigError, match=r"'fleet\.devices' must be a list"):
        settle_sections({"devices": {"a": 1}}, lists=("devices",), inside="fleet.")
