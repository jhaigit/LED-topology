"""The controller's settings as the Settings page shows and changes them.

One table (EDITABLE) of the settings the page can change: for each, its key
in controller.yaml, its fields with their ranges, and what it is for. The
page, its API and the file writer are driven by that table, so the next
setting is an entry here and not a new page or endpoint. One entry for now:
the location.

What the page will never change is not in the table at all: users, tokens,
password hashes, TLS files, the bind address and port. A page that can
change who may log in is the page an attacker wants; those stay behind
access to the host. The read-only part of the page (describe_running_settings) is
built from named values only, so no hash or key can reach it.
"""

import logging
from dataclasses import dataclass
from typing import Any

import yaml

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class NumberField:
    """One number of a setting, with the range it must lie in."""

    key: str
    label: str
    minimum: float
    maximum: float
    hint: str

    def read(self, raw: Any) -> float:
        """The value as a number, or ValueError saying what is wrong."""
        if isinstance(raw, bool) or raw is None:
            raise ValueError(f"{self.label.lower()} is missing or not a number")
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{self.label.lower()} is not a number") from None
        if not self.minimum <= value <= self.maximum:  # also refuses NaN
            raise ValueError(
                f"{self.label.lower()} must be between {self.minimum:g} and {self.maximum:g}"
            )
        return value


@dataclass(frozen=True)
class EditableSetting:
    """A setting the page can change: a top-level key of controller.yaml
    holding a few numbers. It can also be cleared (the key removed)."""

    key: str
    label: str
    description: str
    fields: tuple[NumberField, ...]

    def read(self, raw: Any) -> dict[str, float] | None:
        """A submitted or configured value, checked: a dict of the fields'
        numbers, or None for "not set". Raises ValueError otherwise."""
        if raw is None or raw == {}:
            return None
        if not isinstance(raw, dict):
            names = " and ".join(f.key for f in self.fields)
            raise ValueError(f"{self.key} must have {names}")  # noqa: TRY004 (a 400)
        unknown = set(raw) - {f.key for f in self.fields}
        if unknown:
            raise ValueError(f"{self.key} has no '{min(unknown)}'")
        return {f.key: f.read(raw.get(f.key)) for f in self.fields}


LOCATION = EditableSetting(
    key="location",
    label="Location",
    description=(
        "Where the controller is, for sunrise and sunset. One decimal place is "
        "enough: a tenth of a degree moves the times by less than half a minute. "
        "The time zone is the host's."
    ),
    fields=(
        NumberField("latitude", "Latitude", -90.0, 90.0, "degrees, north positive"),
        NumberField("longitude", "Longitude", -180.0, 180.0, "degrees, east positive"),
    ),
)

EDITABLE: dict[str, EditableSetting] = {LOCATION.key: LOCATION}


def read_location(raw: Any) -> tuple[float, float] | None:
    """`location:` from controller.yaml or from a request, as (latitude,
    longitude); None if it is not set. Raises ValueError if it is wrong."""
    value = LOCATION.read(raw)
    return None if value is None else (value["latitude"], value["longitude"])


def describe_running_settings(
    *,
    name: str,
    display_name: str,
    description: str,
    web_host: str,
    web_port: int,
    web_scheme: str,
    tls_mode: str,
    auth_enabled: bool,
    public_read: bool,
    health_check_interval: float,
    log_level: str,
) -> list[dict[str, Any]]:
    """What the controller is running with, for the read-only part of the
    page: groups of (label, value). Every value is passed in by name, so
    nothing that was not meant to be shown can be."""

    def yes_no(flag: bool) -> str:
        return "yes" if flag else "no"

    return [
        {
            "group": "Device",
            "key": "device",
            "items": [
                ("Name", name),
                ("Display name", display_name),
                ("Description", description),
            ],
        },
        {
            "group": "Web interface",
            "key": "web",
            "items": [
                ("Address", f"{web_scheme}://{web_host}:{web_port}"),
                ("TLS", tls_mode),
                ("Log-in required", yes_no(auth_enabled)),
                ("Readable without logging in", yes_no(public_read)),
            ],
        },
        {
            "group": "Discovery",
            "key": "discovery",
            "items": [("Health check every", f"{health_check_interval:g} s")],
        },
        {"group": "Logging", "key": "logging", "items": [("Level", log_level)]},
    ]


def write_setting(config_path: str, key: str, value: dict[str, Any] | None) -> None:
    """Write one editable setting to controller.yaml, touching only its own
    top-level key (None removes it). Every other key keeps its value; the
    file is rewritten the way "Save Config" rewrites it, which drops
    hand-written comments.

    Raises OSError or ValueError, having written nothing, if the file cannot
    be read as a YAML mapping: a file this cannot understand is not
    overwritten.
    """
    if key not in EDITABLE:
        raise ValueError(f"'{key}' is not a setting this can write")
    try:
        with open(config_path) as f:
            existing = yaml.safe_load(f)
    except FileNotFoundError:
        existing = None
    except yaml.YAMLError as e:
        raise ValueError(f"{config_path} is not readable as YAML: {e}") from e
    if existing is None:
        existing = {}
    if not isinstance(existing, dict):
        raise ValueError(f"{config_path} does not hold a mapping at its top level")  # noqa: TRY004

    if value is None:
        existing.pop(key, None)
    else:
        existing[key] = dict(value)
    # Turned into text before the file is opened, so that a value that
    # cannot be written leaves the file as it was instead of empty.
    text = yaml.dump(existing, default_flow_style=False, sort_keys=False)
    with open(config_path, "w") as f:
        f.write(text)
    logger.info(f"Setting '{key}' written to {config_path}")
