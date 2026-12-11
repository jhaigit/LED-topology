"""Reading a program's YAML config file.

Every LTP program (controller, sink, source, serial sink) reads a file
made of sections: `device:`, `display:`, `routes:` and so on. Two things
about such a file are the same for all of them, and are done here once:

- A section written with nothing under it is read by YAML as None, not as
  an empty mapping or list. An example file has just that wherever a
  section holds only commented-out examples. Read as it comes, it stops the
  program at start with a TypeError. Here it is what it looks like: empty.
- A file that is wrong (not YAML, not sections, a section holding the wrong
  kind of thing) is refused with one line that names the file or the key
  and says what is wrong: ConfigError. A program prints it and exits; a
  traceback tells the person who has to fix the file nothing.
"""

from pathlib import Path
from typing import Any

import yaml


class ConfigError(ValueError):
    """The config file cannot be used as it is. The message names the file
    or the key and says what is wrong, for the person who has to fix it."""


# What a section can be written as when there is nothing in it, besides
# leaving it blank. (Not 0 or False: `routes: no` says something, wrongly.)
EMPTY_SECTIONS: tuple[Any, ...] = ({}, [], "")


def settle_sections(
    holder: dict[str, Any],
    mappings: tuple[str, ...] = (),
    lists: tuple[str, ...] = (),
    inside: str = "",
) -> None:
    """Make each section named, where its key is there, the mapping or the
    list its readers take it for. Changes `holder` in place.

    An empty section (nothing under the key, or `[]`, `{}`, `""`, whichever
    kind it is written as) becomes an empty one of the right kind. A
    section that holds something of the other kind (`routes: yes`, `web:`
    holding a list of things) is a mistake in the file and raises
    ConfigError. It is not skipped: the program would run without what was
    meant, and a program that saves its config would write its running
    state over it.

    `inside` is put before the key in the message, for sections inside a
    section ("web.").
    """
    for keys, kind, word in ((mappings, dict, "a mapping"), (lists, list, "a list")):
        for key in keys:
            if key not in holder:
                continue
            value = holder[key]
            if value is None or value in EMPTY_SECTIONS:
                holder[key] = kind()
            elif not isinstance(value, kind):
                raise ConfigError(
                    f"'{inside}{key}' must be {word}, not {type(value).__name__} ({value!r})"
                )


def load_yaml_config(
    path: str | Path,
    mappings: tuple[str, ...] = (),
    lists: tuple[str, ...] = (),
    nested: dict[str, tuple[str, ...]] | None = None,
) -> dict[str, Any]:
    """Load a config file as a dict of sections.

    `mappings` and `lists` name the sections the program reads, by what
    each holds; `nested` names mapping sections inside a mapping section
    ({"web": ("auth", "tls")}). Each is settled as settle_sections says, so
    the caller can read them without asking again whether they are there,
    empty or None. Sections not named are returned as they were read.

    An empty file is an empty configuration. Raises ConfigError if the
    file is not YAML, is not a mapping of sections, or has a section of the
    wrong kind; OSError if it cannot be read.
    """
    try:
        with open(path) as f:
            config = yaml.safe_load(f)
    except yaml.YAMLError as e:
        raise ConfigError(f"{path} is not valid YAML: {e}") from e
    if config is None:
        return {}
    if not isinstance(config, dict):
        raise ConfigError(
            f"{path} must hold sections (a mapping at its top level), "
            f"not {type(config).__name__}"
        )
    settle_sections(config, mappings, lists)
    for section, keys in (nested or {}).items():
        if section in config:
            settle_sections(config[section], keys, inside=f"{section}.")
    return config
