"""The Settings page and its API (/settings, /api/settings).

The page is for admins only, reads included: it holds where the controller
is. A change applies at once and is written to the config file in the same
step, touching only the setting's own key.
"""

import asyncio
import time
from unittest.mock import MagicMock

import pytest
import yaml

from ltp_controller.input_manager import InputEventManager
from ltp_controller.keystore import KeyStore
from ltp_controller.rule_engine import RuleEngine
from ltp_controller.rules import Action, ActionType, TimeWindow, Trigger, TriggerType
from ltp_controller.security import AuthManager, WebSecuritySettings, hash_password
from ltp_controller.settings import (
    EDITABLE,
    LOCATION,
    describe_running_settings,
    read_location,
    write_setting,
)
from ltp_controller.web.app import create_app

from .rule_harness import ManualClock, make_engine, scheduler_pass, settle, state_of


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr("ltp_controller.security.PBKDF2_ITERATIONS", 1000)


PASSWORDS = {"admin": "admin-pw", "olga": "olga-pw", "vera": "vera-pw"}
ROLES = {"admin": "admin", "olga": "operator", "vera": "viewer"}
HOME = {"latitude": 48.9, "longitude": 2.3}

# A config file as an owner might have written it; the page must leave every
# key but `location` as it is, in this order.
CONFIG_BEFORE = {
    "device": {"name": "hall", "description": "Hall controller"},
    "web": {"host": "0.0.0.0", "port": 8443, "users": [{"name": "admin", "role": "admin"}]},
    "discovery": {"health_check_interval": 10.0},
    "routes": [{"name": "Hall strip", "source": "src-1", "sink": "sink-1", "mode": "direct"}],
    "rules": [],
    "logging": {"level": "info"},
}


def _running_settings() -> list:
    return describe_running_settings(
        name="hall",
        display_name="Hall",
        description="Hall controller",
        web_host="0.0.0.0",
        web_port=8443,
        web_scheme="https",
        tls_mode="auto",
        auth_enabled=True,
        public_read=True,
        health_check_interval=10.0,
        log_level="info",
    )


def _make_client(config_path=None, rule_engine=None, public_read=True):
    """A web client on an app with an admin, an operator and a viewer.
    The engine it changes is on the client as `rule_engine`."""
    controller = MagicMock()
    controller.sinks = []
    controller.sources = []
    controller.fleets = []
    controller.sink_group_manager.groups = []
    controller.sink_group_manager.to_config.return_value = []
    controller.get_sink = lambda _id: None
    controller.get_source = lambda _id: None
    controller._connection_pool = None
    router = MagicMock(routes=[])
    if rule_engine is None:
        rule_engine = RuleEngine(controller, router, None, InputEventManager(MagicMock(), None))
    hashes = {name: hash_password(pw) for name, pw in PASSWORDS.items()}
    auth = AuthManager.from_config(
        {
            "users": [
                {"name": name, "role": ROLES[name], "password_hash": hashes[name]}
                for name in PASSWORDS
            ]
        }
    )
    settings = WebSecuritySettings(
        auth=auth, secret_key=b"t" * 32, secure_cookies=False, public_read=public_read
    )
    app = create_app(
        controller=controller,
        router=router,
        web_security=settings,
        keystore=KeyStore(),
        rule_engine=rule_engine,
        config_path=str(config_path) if config_path else None,
        running_settings=_running_settings(),
    )
    client = app.test_client()
    client.rule_engine = rule_engine
    client.password_hashes = hashes
    client.csrf = {}
    return client


def _login(client, name: str) -> None:
    resp = client.post("/login", data={"username": name, "password": PASSWORDS[name]})
    assert resp.status_code == 302
    page = client.get("/rules").get_data(as_text=True)
    marker = 'name="csrf-token" content="'
    start = page.index(marker) + len(marker)
    client.csrf = {"X-CSRF-Token": page[start : page.index('"', start)]}


def _put(client, **settings):
    return client.put("/api/settings", json=settings, headers=client.csrf)


@pytest.fixture
def config_file(tmp_path):
    path = tmp_path / "controller.yaml"
    path.write_text(yaml.dump(CONFIG_BEFORE, default_flow_style=False, sort_keys=False))
    return path


@pytest.fixture
def admin(config_file):
    client = _make_client(config_file)
    _login(client, "admin")
    return client


# --- an admin ------------------------------------------------------------------


def test_an_admin_can_open_the_page_and_set_the_location(admin):
    page = admin.get("/settings")
    assert page.status_code == 200
    text = " ".join(page.get_data(as_text=True).split())
    assert 'id="location-latitude"' in text and 'id="location-longitude"' in text
    assert "Not set: rules that use sunrise or sunset wait for it." in text
    assert '<a href="/settings" class="active">Settings</a>' in text  # in the navigation
    assert admin.get("/api/settings").get_json() == {
        "settings": {"location": None},
        "config_file": True,
    }

    r = _put(admin, location=HOME)
    assert r.status_code == 200
    assert r.get_json() == {"status": "ok", "saved": True, "settings": {"location": HOME}}
    assert admin.rule_engine.location == (48.9, 2.3)  # applied at once
    assert admin.get("/api/settings").get_json()["settings"] == {"location": HOME}

    text = " ".join(admin.get("/settings").get_data(as_text=True).split())
    assert 'value="48.9"' in text and 'value="2.3"' in text
    assert "With this location" in text  # today's sunrise and sunset, or a polar day
    assert "Location not set" not in admin.get("/rules").get_data(as_text=True)


def test_the_location_can_be_cleared_again(admin, config_file):
    _put(admin, location=HOME)
    r = _put(admin, location=None)
    assert r.status_code == 200 and r.get_json()["settings"] == {"location": None}
    assert admin.rule_engine.location is None
    assert "location" not in yaml.safe_load(config_file.read_text())


def test_whole_numbers_are_taken_as_coordinates(admin):
    r = _put(admin, location={"latitude": -35, "longitude": 150})
    assert r.status_code == 200
    assert admin.rule_engine.location == (-35.0, 150.0)


# --- everyone else ---------------------------------------------------------------


@pytest.mark.parametrize("who", ["olga", "vera", None])  # operator, viewer, not logged in
def test_nobody_but_an_admin_gets_the_page_or_the_coordinates(config_file, who):
    client = _make_client(config_file)
    client.rule_engine.set_location((48.9, 2.3))
    if who:
        _login(client, who)

    for path in ("/settings", "/api/settings"):
        r = client.get(path)
        assert r.status_code == 403, path
        assert "48.9" not in r.get_data(as_text=True)

    r = _put(client, location={"latitude": 1.0, "longitude": 1.0})
    assert r.status_code == (403 if who else 401)
    assert client.rule_engine.location == (48.9, 2.3)
    assert "location" not in yaml.safe_load(config_file.read_text())

    # They can read the rest (public_read is on), and are not shown the link
    # or where the controller is.
    rules_page = client.get("/rules")
    assert rules_page.status_code == 200
    body = rules_page.get_data(as_text=True)
    assert 'href="/settings"' not in body and "48.9" not in body


def test_without_public_read_a_stranger_is_sent_to_log_in(config_file):
    client = _make_client(config_file, public_read=False)
    assert client.get("/settings", headers={"Accept": "text/html"}).status_code == 302
    assert client.get("/api/settings").status_code == 401


def test_a_change_needs_the_csrf_token(admin):
    r = admin.put("/api/settings", json={"location": HOME})  # no token
    assert r.status_code == 403
    assert admin.rule_engine.location is None


# --- what is refused ---------------------------------------------------------------

REFUSED = [
    ({"location": {"latitude": 91, "longitude": 2.3}}, "latitude must be between -90 and 90"),
    ({"location": {"latitude": -90.5, "longitude": 2.3}}, "latitude must be between"),
    ({"location": {"latitude": 48.9, "longitude": 181}}, "longitude must be between -180 and 180"),
    ({"location": {"latitude": 48.9}}, "longitude is missing"),
    ({"location": {"latitude": "north", "longitude": 2.3}}, "latitude is not a number"),
    ({"location": {"latitude": True, "longitude": 2.3}}, "latitude is missing or not a number"),
    ({"location": {"latitude": float("nan"), "longitude": 2.3}}, "latitude must be between"),
    ({"location": {"latitude": 48.9, "longitude": 2.3, "height": 35}}, "no 'height'"),
    ({"location": [48.9, 2.3]}, "location must have latitude and longitude"),
    ({"location": "Paris"}, "location must have latitude and longitude"),
    ({"web": {"port": 80}}, "'web' is not a setting that can be changed here"),
    ({"location": HOME, "logging": {"level": "debug"}}, "'logging' is not a setting"),
    ({}, "No settings given"),
]


@pytest.mark.parametrize("body, words", REFUSED)
def test_a_value_that_cannot_be_right_is_a_400_and_changes_nothing(admin, config_file, body, words):
    before = config_file.read_text()
    r = admin.put("/api/settings", json=body, headers=admin.csrf)
    assert r.status_code == 400
    assert words in r.get_json()["error"]
    assert admin.rule_engine.location is None
    assert config_file.read_text() == before


def test_a_body_that_is_not_json_is_a_400(admin):
    r = admin.put("/api/settings", data="location=here", headers=admin.csrf)
    assert r.status_code == 400


# --- the config file -----------------------------------------------------------------


def test_a_change_is_in_the_file_with_every_other_key_as_it_was(admin, config_file):
    _put(admin, location=HOME)
    after = yaml.safe_load(config_file.read_text())
    assert after == {**CONFIG_BEFORE, "location": HOME}
    assert list(after) == [*CONFIG_BEFORE, "location"]  # and in the order they were in

    _put(admin, location={"latitude": 60.2, "longitude": 24.9})  # changed in place
    after = yaml.safe_load(config_file.read_text())
    assert after == {**CONFIG_BEFORE, "location": {"latitude": 60.2, "longitude": 24.9}}


def test_rules_made_since_the_last_save_are_not_written_by_it(admin, config_file):
    made = admin.post(
        "/api/rules",
        json={
            "name": "Porch",
            "trigger": {"type": "time_window", "from": "sunset", "to": "23:30"},
            "actions": [{"type": "enable_route", "target_id": "hall"}],
        },
        headers=admin.csrf,
    )
    assert made.status_code == 201
    _put(admin, location=HOME)
    assert yaml.safe_load(config_file.read_text())["rules"] == []


def test_a_later_save_config_keeps_the_location(admin, config_file):
    _put(admin, location=HOME)
    saved = admin.post("/api/config/save", headers=admin.csrf)
    assert saved.status_code == 200
    after = yaml.safe_load(config_file.read_text())
    assert after["location"] == HOME
    assert after["device"] == CONFIG_BEFORE["device"] and after["web"] == CONFIG_BEFORE["web"]


def test_started_without_a_config_file_a_change_applies_and_says_it_was_not_saved():
    client = _make_client(config_path=None)
    _login(client, "admin")
    assert client.get("/api/settings").get_json()["config_file"] is False
    r = _put(client, location=HOME)
    assert r.status_code == 200
    body = r.get_json()
    assert body["saved"] is False and "without a config file" in body["note"]
    assert client.rule_engine.location == (48.9, 2.3)
    page = " ".join(client.get("/settings").get_data(as_text=True).split())
    assert "started without a config file" in page


def test_a_file_that_cannot_be_written_is_said_and_the_change_still_applies(admin, config_file):
    config_file.write_text("- not\n- a mapping\n")
    r = _put(admin, location=HOME)
    assert r.status_code == 200
    body = r.get_json()
    assert body["saved"] is False and "not saved to the config file" in body["note"]
    assert admin.rule_engine.location == (48.9, 2.3)
    assert config_file.read_text() == "- not\n- a mapping\n"  # and it was left alone


def test_write_setting_only_writes_what_the_page_can_change(config_file):
    before = config_file.read_text()
    with pytest.raises(ValueError, match="not a setting this can write"):
        write_setting(str(config_file), "web", {"port": 80})
    assert config_file.read_text() == before
    assert list(EDITABLE) == ["location"]


def test_write_setting_makes_the_file_if_there_is_none(tmp_path):
    path = tmp_path / "new.yaml"
    write_setting(str(path), "location", HOME)
    assert yaml.safe_load(path.read_text()) == {"location": HOME}


def test_the_location_in_a_config_file_is_read_and_checked():
    assert read_location(None) is None
    assert read_location({}) is None
    assert read_location({"latitude": 48.9, "longitude": 2.3}) == (48.9, 2.3)
    assert read_location({"latitude": "48.9", "longitude": "-2.3"}) == (48.9, -2.3)  # as text
    with pytest.raises(ValueError, match="latitude must be between"):
        read_location({"latitude": 148.9, "longitude": 2.3})
    assert [f.key for f in LOCATION.fields] == ["latitude", "longitude"]


# --- the read-only part ------------------------------------------------------------------


def test_the_page_shows_what_the_controller_runs_with_and_no_hash_or_key(admin):
    page = admin.get("/settings").get_data(as_text=True)
    text = " ".join(page.split())
    for label, value in (
        ("Name", "hall"),
        ("Display name", "Hall"),
        ("Description", "Hall controller"),
        ("Address", "https://0.0.0.0:8443"),
        ("TLS", "auto"),
        ("Log-in required", "yes"),
        ("Readable without logging in", "yes"),
        ("Health check every", "10 s"),
        ("Level", "info"),
    ):
        assert f'<tr><th scope="row">{label}</th><td>{value}</td></tr>' in text, label
    for secret in admin.password_hashes.values():
        assert secret not in page
    assert "pbkdf2" not in page.lower() and "password_hash" not in page
    assert ("t" * 32) not in page  # the session secret


def test_only_named_values_reach_the_read_only_part():
    """describe_running_settings takes each value by name, so that passing it
    a whole config section (with its hashes) is not something one can do."""
    with pytest.raises(TypeError):
        describe_running_settings({"web": {"users": []}})  # type: ignore[call-arg, misc]
    shown = _running_settings()
    assert [group["key"] for group in shown] == ["device", "web", "discovery", "logging"]
    labels = [label for group in shown for label, _ in group["items"]]
    assert not any("hash" in label.lower() or "key" in label.lower() for label in labels)


# --- with the engine: a sun rule before and after the location is set -----------------------

ROUTE = "hall"


@pytest.fixture
def utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


async def test_a_sun_rule_does_nothing_until_the_location_is_set_on_the_page(utc, config_file):
    # 21 December at 40 N on the Greenwich meridian: sunset is at 16:38 UTC.
    engine, parts = make_engine(ManualClock("2026-12-21 20:00:00"))
    client = _make_client(config_file, rule_engine=engine)
    _login(client, "admin")
    engine.set_event_loop(asyncio.get_running_loop())
    engine.start()
    porch = engine.create_rule(
        "Porch light",
        Trigger(type=TriggerType.TIME_WINDOW, window=TimeWindow("sunset", "sunrise")),
        [Action(type=ActionType.ENABLE_ROUTE, target_id=ROUTE)],
    )
    await scheduler_pass(engine)
    assert parts.log == [] and state_of(engine, porch) is None
    api_rule = client.get(f"/api/rules/{porch.id}").get_json()
    assert api_rule["status"]["needs_location"] is True

    r = _put(client, location={"latitude": 40.0, "longitude": 0.0})
    assert r.status_code == 200 and r.get_json()["saved"] is True
    await settle()
    assert parts.log == [("enable_route", ROUTE)]  # it is night there: on at once
    assert state_of(engine, porch) == "on"
    assert "needs_location" not in client.get(f"/api/rules/{porch.id}").get_json()["status"]
    assert engine.sun_today()["sunset"] == "16:38"
    assert "sunset <strong>16:38</strong>" in client.get("/settings").get_data(as_text=True)
    engine.stop()
    await settle()
