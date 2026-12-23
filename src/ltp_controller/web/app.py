"""Flask web application for LTP Controller."""

import asyncio
import logging
import os
import secrets
import subprocess
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, render_template, request

from ltp_controller import __version__
from ltp_controller.controller import Controller
from ltp_controller.security import WebSecuritySettings
from ltp_controller.settings import EDITABLE, read_location, write_setting
from ltp_controller.web.auth import init_auth
from ltp_controller.input_manager import InputEventManager
from ltp_controller.router import Route, RouteMode, RouteTransform, RoutingEngine
from ltp_controller.rule_engine import KEEP, RuleEngine
from ltp_controller.rules import (
    Action,
    ActionType,
    ComparisonOp,
    TimeWindow,
    Trigger,
    TriggerType,
)
from ltp_controller.scalar_sources import ScalarSourceManager, SCALAR_SOURCE_TYPES
from ltp_controller.sequence import SequenceManager, SequenceStep, SequenceState
from ltp_controller.sink_control import SinkController
from ltp_controller.virtual_sources import VirtualSourceManager, VIRTUAL_SOURCE_TYPES

logger = logging.getLogger(__name__)


def _git_revision() -> str | None:
    """Short git commit ID of the running checkout, or None when not running
    from a git checkout (e.g. an installed wheel) or git is unavailable."""
    try:
        result = subprocess.run(
            # --exclude '*' skips all tags so this always yields the bare
            # short commit hash, with a -dirty suffix for local modifications.
            [
                "git",
                "-C",
                str(Path(__file__).parent),
                "describe",
                "--always",
                "--dirty",
                "--exclude",
                "*",
            ],
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None


def create_app(
    controller: Controller,
    router: RoutingEngine,
    sink_controller: SinkController | None = None,
    virtual_source_manager: VirtualSourceManager | None = None,
    scalar_source_manager: ScalarSourceManager | None = None,
    input_manager: InputEventManager | None = None,
    rule_engine: RuleEngine | None = None,
    sequence_manager: SequenceManager | None = None,
    event_loop: asyncio.AbstractEventLoop | None = None,
    config_path: str | None = None,
    web_security: WebSecuritySettings | None = None,
    keystore: Any = None,
    fleet_store: Any = None,
    fleet_identity: Any = None,
    running_settings: list[dict[str, Any]] | None = None,
) -> Flask:
    """Create and configure the Flask application."""
    template_dir = Path(__file__).parent / "templates"
    static_dir = Path(__file__).parent / "static"

    app = Flask(
        __name__,
        template_folder=str(template_dir),
        static_folder=str(static_dir),
    )

    # Store references
    app.config["controller"] = controller
    app.config["router"] = router
    app.config["sink_controller"] = sink_controller
    app.config["virtual_source_manager"] = virtual_source_manager
    app.config["scalar_source_manager"] = scalar_source_manager
    app.config["input_manager"] = input_manager
    app.config["rule_engine"] = rule_engine
    app.config["sequence_manager"] = sequence_manager
    app.config["event_loop"] = event_loop
    app.config["config_path"] = config_path
    app.config["keystore"] = keystore
    app.config["fleet_store"] = fleet_store
    app.config["fleet_identity"] = fleet_identity
    app.config["scenes"] = {}  # Scene storage: {id: scene_dict}

    # Security: session signing, cookie flags, auth gate + policy. With no
    # settings (tests, embedded use) auth is disabled and behavior is open,
    # exactly as before — cli.py decides whether that is acceptable.
    if web_security is None:
        web_security = WebSecuritySettings()
    app.secret_key = web_security.secret_key or os.urandom(32)
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        SESSION_COOKIE_SECURE=web_security.secure_cookies,
    )
    if web_security.trust_proxy:
        from werkzeug.middleware.proxy_fix import ProxyFix

        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)  # type: ignore[method-assign]
    init_auth(app, web_security)

    git_revision = _git_revision()

    @app.context_processor
    def inject_version() -> dict[str, Any]:
        return {"app_version": __version__, "git_revision": git_revision}

    # Helper to run async code from sync Flask handlers
    def run_async(coro: Any) -> Any:
        loop = app.config.get("event_loop")

        if loop and loop.is_running():
            # Schedule on the controller's event loop
            future = asyncio.run_coroutine_threadsafe(coro, loop)
            return future.result(timeout=10)
        else:
            # Fallback to creating a new loop
            return asyncio.run(coro)

    # Run a *synchronous* engine method on the event-loop thread, from a Flask
    # worker thread. Use this for engine mutators that touch asyncio primitives
    # or state the loop also reads (sequence create/update/delete cancel tasks
    # and set events; render_frame mutates per-source animation buffers that the
    # router renders on the loop thread). Running them anywhere else is a race.
    def run_on_loop(fn: Any, *args: Any, **kwargs: Any) -> Any:
        async def _call() -> Any:
            return fn(*args, **kwargs)

        return run_async(_call())

    def _coerce_dimensions(dims: Any) -> list[int]:
        """Validate/coerce request output_dimensions. Raises ValueError on bad input."""
        if not isinstance(dims, (list, tuple)) or not dims:
            raise ValueError("output_dimensions must be a non-empty list")
        out = []
        for d in dims:
            try:
                di = int(d)
            except (TypeError, ValueError):
                raise ValueError(f"output_dimensions entries must be integers, got {d!r}")
            if di < 1:
                raise ValueError("output_dimensions entries must be >= 1")
            out.append(di)
        return out

    def _coerce_frame_rate(rate: Any) -> float:
        """Validate/coerce request frame_rate. Raises ValueError on bad input."""
        try:
            r = float(rate)
        except (TypeError, ValueError):
            raise ValueError(f"frame_rate must be a number, got {rate!r}")
        if r <= 0:
            raise ValueError("frame_rate must be > 0")
        return r

    # ==================== Pages ====================

    @app.route("/")
    def dashboard() -> str:
        """Dashboard page."""
        return render_template(
            "dashboard.html",
            sources=controller.sources,
            sinks=controller.sinks,
            routes=router.routes,
            virtual_sources=virtual_source_manager.sources if virtual_source_manager else [],
            sources_json=[s.to_dict() for s in controller.sources],
            sinks_json=[s.to_dict() for s in controller.sinks],
            routes_json=[r.to_dict() for r in router.routes],
            vs_json=[
                vs.to_dict()
                for vs in (virtual_source_manager.sources if virtual_source_manager else [])
            ],
            groups_json=[g.to_dict() for g in controller.sink_group_manager.groups],
        )

    @app.route("/sources")
    def sources_page() -> str:
        """Sources management page."""
        return render_template("sources.html", sources=controller.sources)

    @app.route("/sinks")
    def sinks_page() -> str:
        """Sinks management page."""
        return render_template("sinks.html", sinks=controller.sinks)

    @app.route("/fleets")
    def fleets_page() -> str:
        """Serial-sink fleet enrollment page (Phase 5.1)."""
        return render_template("fleets.html")

    @app.route("/routes")
    def routes_page() -> str:
        """Routes management page."""
        return render_template(
            "routes.html",
            routes=router.routes,
            sources=controller.sources,
            sinks=controller.sinks,
            virtual_sources=virtual_source_manager.sources if virtual_source_manager else [],
        )

    @app.route("/virtual-sources")
    def virtual_sources_page() -> str:
        """Virtual sources management page."""
        return render_template(
            "virtual_sources.html",
            virtual_sources=virtual_source_manager.sources if virtual_source_manager else [],
        )

    @app.route("/paint/<sink_id>")
    def paint_page(sink_id: str) -> str:
        """Paint interface for a sink."""
        sink = controller.get_sink(sink_id)
        if not sink:
            return "Sink not found", 404
        return render_template("paint.html", sink=sink)

    # ==================== API: Sources ====================

    @app.route("/api/sources")
    def api_sources() -> Any:
        """List all sources."""
        return jsonify([s.to_dict() for s in controller.sources])

    @app.route("/api/sources/<source_id>")
    def api_source(source_id: str) -> Any:
        """Get source details."""
        source = controller.get_source(source_id)
        if not source:
            return jsonify({"error": "Source not found"}), 404
        return jsonify(source.to_dict())

    @app.route("/api/sources/<source_id>/controls", methods=["GET", "PUT"])
    def api_source_controls(source_id: str) -> Any:
        """Get or set source controls."""
        source = controller.get_source(source_id)
        if not source:
            return jsonify({"error": "Source not found"}), 404

        if request.method == "GET":
            return jsonify(source.control_values)

        # PUT
        values = request.get_json()
        if not values:
            return jsonify({"error": "No values provided"}), 400

        results = {}
        for control_id, value in values.items():
            try:
                success = run_async(controller.set_device_control(source, control_id, value))
                results[control_id] = "ok" if success else "error"
            except TimeoutError:
                results[control_id] = "timeout"
            except Exception:
                results[control_id] = "error"

        has_errors = any(v != "ok" for v in results.values())
        status_code = 504 if results and all(v == "timeout" for v in results.values()) else 200
        return (
            jsonify({"status": "partial" if has_errors else "ok", "results": results}),
            status_code,
        )

    @app.route("/api/sources/<source_id>/refresh", methods=["POST"])
    def api_source_refresh(source_id: str) -> Any:
        """Refresh source info."""
        source = controller.get_source(source_id)
        if not source:
            return jsonify({"error": "Source not found"}), 404

        try:
            run_async(controller.refresh_device(source))
        except TimeoutError:
            return jsonify({"error": "Device did not respond"}), 504
        return jsonify({"status": "ok"})

    # ==================== API: Sinks ====================

    @app.route("/api/sinks")
    def api_sinks() -> Any:
        """List all sinks."""
        return jsonify([s.to_dict() for s in controller.sinks])

    @app.route("/api/sinks/<sink_id>")
    def api_sink(sink_id: str) -> Any:
        """Get sink details."""
        sink = controller.get_sink(sink_id)
        if not sink:
            return jsonify({"error": "Sink not found"}), 404
        return jsonify(sink.to_dict())

    @app.route("/api/sinks/<sink_id>/controls", methods=["GET", "PUT"])
    def api_sink_controls(sink_id: str) -> Any:
        """Get or set sink controls."""
        sink = controller.get_sink(sink_id)
        if not sink:
            return jsonify({"error": "Sink not found"}), 404

        if request.method == "GET":
            return jsonify(sink.control_values)

        # PUT
        values = request.get_json()
        if not values:
            return jsonify({"error": "No values provided"}), 400

        results = {}
        for control_id, value in values.items():
            try:
                success = run_async(controller.set_device_control(sink, control_id, value))
                results[control_id] = "ok" if success else "error"
            except (TimeoutError, Exception) as e:
                results[control_id] = "timeout" if isinstance(e, TimeoutError) else "error"

        has_errors = any(v != "ok" for v in results.values())
        status_code = 504 if all(v == "timeout" for v in results.values()) else 200
        return (
            jsonify({"status": "partial" if has_errors else "ok", "results": results}),
            status_code,
        )

    # ==================== API: Device Auth Keys (Layer 2) ====================
    #
    # Admin-only management of the per-device pre-shared keys the controller
    # uses to claim a device (proposal §Key Management, Phase 4a). The key
    # itself is only ever returned once, at generation — never on a GET.
    # Policy entries in web/auth.py gate these to admin explicitly (otherwise
    # the operator-scoped /api/sinks/<id> rule would capture them).

    def _reclaim_after_key_change(sink_id: str) -> None:
        """Drop + reconnect a sink so it re-reads the keystore and claims with
        the new key. Best-effort: silently skipped without a running loop."""
        pool = getattr(controller, "_connection_pool", None)
        loop = app.config.get("event_loop")
        if pool is None or loop is None or not getattr(loop, "is_running", lambda: False)():
            return
        try:
            run_async(pool.reclaim(sink_id))
        except Exception as e:  # pragma: no cover - best effort
            logger.warning(f"Re-claim after key change failed for {sink_id}: {e}")

    def _provisioning_hint(sink: Any, hexkey: str) -> dict[str, Any]:
        """Tell the operator how to get the SAME key onto the device side,
        which differs by device class and never happens over the LAN."""
        desc = ""
        try:
            desc = (sink.device.properties or {}).get("desc", "") or ""
        except Exception:
            desc = ""
        looks_serial = "/dev/tty" in desc or "serial" in desc.lower() or "arduino" in desc.lower()
        return {
            "key": hexkey,
            "likely_class": "serial" if looks_serial else "network",
            "network_device": (
                f"On the device USB console: `auth-key {hexkey}` then `save` and `reboot`."
            ),
            "serial_bridge": (
                "Add to the device's serial-fleet.yaml override and restart the "
                f'fleet:\n  auth_psk: "{hexkey}"'
            ),
        }

    def _owning_fleet(sink: Any) -> Any:
        """The trusted fleet that hosts this (serial) device, matched by host, or
        None. Serial devices are advertised from their fleet's host, so a pinned
        fleet on the same host owns them (Phase 5.2 provisioning target)."""
        store = app.config.get("fleet_store")
        if store is None:
            return None
        try:
            host = (sink.device.host or "").rstrip(".").lower()
        except Exception:
            return None
        if not host:
            return None
        for f in store.all():
            if (f.host or "").rstrip(".").lower() == host:
                return f
        return None

    def _push_to_fleet(fleet: Any, device_id: str, psk_hex: str | None) -> dict[str, Any]:
        """Push a key (or None to disable) to a trusted fleet over the encrypted
        channel. Returns a small status dict for the API response."""
        from ltp_controller.fleet_manager import provision_device

        ident = app.config.get("fleet_identity")
        label = fleet.name or fleet.fingerprint
        if ident is None:
            return {"fleet": label, "ok": False, "message": "no controller identity"}
        try:
            message = run_async(provision_device(ident, fleet, device_id, psk_hex))
            return {"fleet": label, "ok": True, "message": message}
        except Exception as e:  # noqa: BLE001 - surfaced to the operator
            logger.warning("Fleet push to %s failed: %s", label, e)
            return {"fleet": label, "ok": False, "message": str(e)}

    @app.route("/api/sinks/<sink_id>/key", methods=["GET"])
    def api_sink_key_status(sink_id: str) -> Any:
        """Pairing status for a device. Never returns the key material."""
        sink = controller.get_sink(sink_id)
        if not sink:
            return jsonify({"error": "Sink not found"}), 404
        ks = app.config.get("keystore")
        auth_mode = "none"
        try:
            auth_mode = (sink.device.properties or {}).get("auth", "none") or "none"
        except Exception:
            pass
        return jsonify(
            {
                "device_id": sink_id,
                "has_key": bool(ks and ks.has_key(sink_id)),
                "auth_state": getattr(sink, "auth_state", "none"),
                "auth_mode": auth_mode,
                "keystore_available": ks is not None,
            }
        )

    @app.route("/api/sinks/<sink_id>/key", methods=["POST"])
    def api_sink_key_set(sink_id: str) -> Any:
        """Associate a key with a device.

        Body (all optional):
          - key: 32 hex chars to associate a key the device already holds
                 (e.g. one typed into an ESP32 console). Omit to generate.
          - rotate: true to replace an existing key (else 409 if one exists).
        A freshly generated key is returned ONCE in the response; a caller-
        supplied key is never echoed back.
        """
        sink = controller.get_sink(sink_id)
        if not sink:
            return jsonify({"error": "Sink not found"}), 404
        ks = app.config.get("keystore")
        if ks is None:
            return jsonify({"error": "keystore not configured"}), 409

        body = request.get_json(silent=True) or {}
        had_key = ks.has_key(sink_id)
        if had_key and not body.get("rotate"):
            return (
                jsonify({"error": "device already keyed; pass rotate=true to replace"}),
                409,
            )

        supplied = body.get("key")
        generated = False
        if supplied:
            try:
                key = bytes.fromhex(str(supplied))
            except ValueError:
                return jsonify({"error": "key must be hex"}), 400
            if len(key) != 16:
                return jsonify({"error": "key must be 16 bytes (32 hex chars)"}), 400
        else:
            key = secrets.token_bytes(16)
            generated = True

        ks.set_key(sink_id, key)  # persists 0600
        logger.info(
            "Device key %s for %s (%s)",
            "rotated" if had_key else "set",
            sink_id,
            "generated" if generated else "supplied",
        )

        resp: dict[str, Any] = {"device_id": sink_id, "has_key": True, "rotated": had_key}
        # If a trusted fleet hosts this (serial) device, push the key to it over
        # the encrypted channel — no YAML editing. Otherwise fall back to the
        # manual provisioning hint (network devices, or an un-enrolled fleet).
        fleet = _owning_fleet(sink)
        if fleet is not None:
            resp["fleet_push"] = _push_to_fleet(fleet, sink_id, key.hex())
        elif generated:
            # Shown once — the operator must now provision the device side.
            resp["provisioning"] = _provisioning_hint(sink, key.hex())
        _reclaim_after_key_change(sink_id)
        return jsonify(resp)

    @app.route("/api/sinks/<sink_id>/key", methods=["DELETE"])
    def api_sink_key_delete(sink_id: str) -> Any:
        """Unpair: remove the device's key and reconnect (drops the lease). If a
        trusted fleet hosts the device, also push a disable so the bridge stops
        requiring auth."""
        ks = app.config.get("keystore")
        if ks is None:
            return jsonify({"error": "keystore not configured"}), 409
        ks.remove_key(sink_id)
        resp: dict[str, Any] = {"device_id": sink_id, "has_key": False}
        sink = controller.get_sink(sink_id)
        fleet = _owning_fleet(sink) if sink else None
        if fleet is not None:
            resp["fleet_push"] = _push_to_fleet(fleet, sink_id, None)
        _reclaim_after_key_change(sink_id)
        logger.info("Device key removed for %s", sink_id)
        return jsonify(resp)

    @app.route("/api/sinks/<sink_id>/pair", methods=["POST"])
    def api_sink_pair(sink_id: str) -> Any:
        """X25519+PIN pairing (Phase 4b): derive the PSK with a network device
        over ECDH — nothing secret crosses the wire. The device must already be
        in an armed pairing window showing the PIN on its display; the operator
        types that PIN here."""
        sink = controller.get_sink(sink_id)
        if not sink:
            return jsonify({"error": "Sink not found"}), 404
        body = request.get_json(silent=True) or {}
        pin = str(body.get("pin", "")).strip()
        if not pin:
            return jsonify({"error": "pin required"}), 400
        pool = getattr(controller, "_connection_pool", None)
        if pool is None:
            return jsonify({"error": "no connection pool"}), 409
        try:
            ok, message = run_async(pool.pair_device(sink_id, pin))
        except Exception as e:  # pragma: no cover - transport failure
            return jsonify({"paired": False, "error": str(e)}), 502
        if not ok:
            return jsonify({"paired": False, "error": message}), 400
        return jsonify({"paired": True, "has_key": True, "device_id": sink_id})

    # ==================== Fleets (Phase 5.1) ====================

    def _fleet_view() -> list[dict[str, Any]]:
        """Merge discovered fleets with the pinned/trusted store into one list."""
        from libltp.fleet_enroll import fingerprint as _fpr

        store = app.config.get("fleet_store")
        trusted = {f.fleet_pub.hex(): f for f in (store.all() if store else [])}
        seen: set[str] = set()
        rows: list[dict[str, Any]] = []
        for dev in getattr(controller, "fleets", []):
            pub = (dev.properties or {}).get("fleet_pub", "")
            seen.add(pub)
            pinned = trusted.get(pub)
            rows.append(
                {
                    "fleet_pub": pub,
                    "fingerprint": (dev.properties or {}).get("fpr", "")
                    or (_fpr(bytes.fromhex(pub)) if pub else ""),
                    "name": dev.display_name,
                    "host": dev.host,
                    "port": dev.port,
                    "online": True,
                    "trusted": pinned is not None,
                    "device_enrolled": (dev.properties or {}).get("enrolled") == "1",
                }
            )
        # Trusted fleets that aren't currently advertising (offline).
        for pub, f in trusted.items():
            if pub in seen:
                continue
            rows.append(
                {
                    "fleet_pub": pub,
                    "fingerprint": f.fingerprint,
                    "name": f.name,
                    "host": f.host,
                    "port": f.port,
                    "online": False,
                    "trusted": True,
                    "device_enrolled": True,
                }
            )
        return rows

    @app.route("/api/fleets", methods=["GET"])
    def api_fleets() -> Any:
        """List discovered + trusted fleets (never returns channel keys)."""
        store = app.config.get("fleet_store")
        ident = app.config.get("fleet_identity")
        return jsonify(
            {
                "fleets": _fleet_view(),
                "controller_fingerprint": ident.fingerprint if ident else None,
                "store_available": store is not None,
            }
        )

    @app.route("/api/fleets/<fleet_pub>/enroll", methods=["POST"])
    def api_fleet_enroll(fleet_pub: str) -> Any:
        """Enroll (pin) a discovered fleet: run the TOFU X25519 handshake and
        store the derived channel key. Admin-only (see auth policy)."""
        from libltp.fleet_enroll import EnrollError
        from ltp_controller.fleet_manager import enroll_fleet as _enroll

        store = app.config.get("fleet_store")
        ident = app.config.get("fleet_identity")
        if store is None or ident is None:
            return jsonify({"error": "fleet store not configured"}), 409
        try:
            expected_pub = bytes.fromhex(fleet_pub)
        except ValueError:
            return jsonify({"error": "fleet_pub must be hex"}), 400

        target = next(
            (r for r in _fleet_view() if r["fleet_pub"] == fleet_pub and r["online"]),
            None,
        )
        if target is None:
            return jsonify({"error": "fleet not currently discoverable"}), 404
        try:
            pinned = run_async(
                _enroll(ident, target["host"], int(target["port"]), expected_pub)
            )
        except EnrollError as e:
            return jsonify({"enrolled": False, "error": str(e)}), 400
        except Exception as e:  # pragma: no cover - transport failure
            return jsonify({"enrolled": False, "error": str(e)}), 502
        pinned.name = target["name"]
        store.pin(pinned)
        logger.info("Enrolled fleet %s (%s)", pinned.fingerprint, target["name"])
        return jsonify(
            {"enrolled": True, "fleet_pub": fleet_pub, "fingerprint": pinned.fingerprint}
        )

    @app.route("/api/fleets/<fleet_pub>", methods=["DELETE"])
    def api_fleet_revoke(fleet_pub: str) -> Any:
        """Revoke trust in a fleet (drops the pinned key + channel secret)."""
        store = app.config.get("fleet_store")
        if store is None:
            return jsonify({"error": "fleet store not configured"}), 409
        removed = store.revoke(fleet_pub)
        if not removed:
            return jsonify({"error": "fleet not trusted"}), 404
        logger.info("Revoked fleet %s", fleet_pub)
        return jsonify({"revoked": True, "fleet_pub": fleet_pub})

    @app.route("/api/sinks/<sink_id>/refresh", methods=["POST"])
    def api_sink_refresh(sink_id: str) -> Any:
        """Refresh sink info."""
        sink = controller.get_sink(sink_id)
        if not sink:
            return jsonify({"error": "Sink not found"}), 404

        try:
            run_async(controller.refresh_device(sink))
            return jsonify({"status": "ok"})
        except TimeoutError:
            return jsonify({"error": "Device did not respond in time"}), 504

    @app.route("/api/sinks/purge", methods=["POST"])
    def api_sinks_purge() -> Any:
        """Remove all offline sinks."""
        purged_ids = [s.id for s in controller.sinks if not s.online]
        count = controller.purge_offline_sinks()
        # Delete routes that used purged sinks
        for route in list(router.routes):
            if route.sink_id in purged_ids:
                run_async(router.delete_route(route.id))
        return jsonify({"status": "ok", "removed": count})

    @app.route("/api/sources/purge", methods=["POST"])
    def api_sources_purge() -> Any:
        """Remove all offline sources."""
        purged_ids = [s.id for s in controller.sources if not s.online]
        count = controller.purge_offline_sources()
        # Delete routes that used purged sources
        for route in list(router.routes):
            if route.source_id in purged_ids:
                run_async(router.delete_route(route.id))
        return jsonify({"status": "ok", "removed": count})

    # ==================== API: Sink Fill ====================

    @app.route("/api/sinks/<sink_id>/fill", methods=["POST"])
    def api_sink_fill(sink_id: str) -> Any:
        """Fill sink with color/pattern.

        Body formats:
        - {"type": "solid", "color": [255, 0, 0]}
        - {"type": "gradient", "colors": [[255,0,0], [0,0,255]]}
        - {"type": "sections", "sections": [{"start": 0, "end": 30, "color": [255,0,0]}]}
        """
        if not sink_controller:
            return jsonify({"error": "Sink controller not initialized"}), 503

        data = request.get_json()
        if not data:
            return jsonify({"error": "No data provided"}), 400

        fill_type = data.get("type", "solid")

        if fill_type == "solid":
            color = data.get("color", [255, 255, 255])
            if len(color) < 3:
                return jsonify({"error": "Color must have 3 components (RGB)"}), 400
            result = run_async(sink_controller.fill_solid(sink_id, tuple(color[:3])))

        elif fill_type == "gradient":
            colors = data.get("colors", [])
            if len(colors) < 2:
                return jsonify({"error": "Gradient requires at least 2 colors"}), 400
            color_tuples = [tuple(c[:3]) for c in colors if len(c) >= 3]
            result = run_async(sink_controller.fill_gradient(sink_id, color_tuples))

        elif fill_type == "sections":
            sections = data.get("sections", [])
            if not sections:
                return jsonify({"error": "No sections provided"}), 400
            background = tuple(data.get("background", [0, 0, 0])[:3])
            result = run_async(sink_controller.fill_sections(sink_id, sections, background))

        else:
            return jsonify({"error": f"Unknown fill type: {fill_type}"}), 400

        if result.get("status") == "error":
            return jsonify(result), 400

        return jsonify(result)

    @app.route("/api/sinks/<sink_id>/clear", methods=["POST"])
    def api_sink_clear(sink_id: str) -> Any:
        """Clear sink (fill with black)."""
        if not sink_controller:
            return jsonify({"error": "Sink controller not initialized"}), 503

        result = run_async(sink_controller.clear(sink_id))

        if result.get("status") == "error":
            return jsonify(result), 400

        return jsonify(result)

    # ==================== API: Sink Paint (Direct Pixel Manipulation) ====================

    @app.route("/api/sinks/<sink_id>/paint", methods=["POST"])
    def api_sink_paint(sink_id: str) -> Any:
        """Paint pixels directly on a sink.

        Body formats:
        - {"pixels": {0: [255,0,0], 5: [0,255,0]}}  # Sparse pixel map
        - {"x": 5, "y": 2, "color": [255,0,0]}  # Single pixel by coordinate
        - {"index": 10, "color": [255,0,0]}  # Single pixel by index
        - {"range": [0, 10], "color": [255,0,0]}  # Fill a range
        """
        if not sink_controller:
            return jsonify({"error": "Sink controller not initialized"}), 503

        data = request.get_json()
        if not data:
            return jsonify({"error": "No data provided"}), 400

        result = run_async(sink_controller.paint_pixels(sink_id, data))

        if result.get("status") == "error":
            return jsonify(result), 400

        return jsonify(result)

    @app.route("/api/sinks/<sink_id>/paint/text", methods=["POST"])
    def api_sink_paint_text(sink_id: str) -> Any:
        """Paint text on a sink.

        Request body (JSON):
        {
            "text": "Hello",           // Text to display (required)
            "color": "#FFFFFF",        // Text color (hex or [r,g,b])
            "background": "#000000",   // Background color
            "font": "5x7",             // Font: "5x7", "4x6", "3x5"
            "x": 0,                    // X offset
            "y": 0,                    // Y offset
            "align": "center",         // "left", "center", "right"
            "vertical_align": "middle", // "top", "middle", "bottom"
            "clear": true              // Clear before drawing
        }
        """
        if not sink_controller:
            return jsonify({"error": "Sink controller not initialized"}), 503

        data = request.get_json()
        if not data:
            return jsonify({"error": "No data provided"}), 400

        if "text" not in data:
            return jsonify({"error": "No text specified"}), 400

        result = run_async(sink_controller.paint_text(sink_id, data))

        if result.get("status") == "error":
            return jsonify(result), 400

        return jsonify(result)

    @app.route("/api/sinks/<sink_id>/paint/image", methods=["POST"])
    def api_sink_paint_image(sink_id: str) -> Any:
        """Paint an uploaded image on a sink.

        Accepts multipart form data with:
        - file: Image file (png, jpg, jpeg, bmp, webp, gif)
        - fit: Fit mode - "contain" (default), "cover", "stretch"
        """
        if not sink_controller:
            return jsonify({"error": "Sink controller not initialized"}), 503

        if "file" not in request.files:
            return jsonify({"error": "No file uploaded"}), 400

        file = request.files["file"]
        if not file.filename:
            return jsonify({"error": "No file selected"}), 400

        # Validate extension
        allowed_ext = {"png", "jpg", "jpeg", "bmp", "webp", "gif"}
        ext = file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else ""
        if ext not in allowed_ext:
            return jsonify({"error": f"Unsupported format: .{ext}"}), 400

        # Read file data (limit 10MB)
        image_data = file.read()
        if len(image_data) > 10 * 1024 * 1024:
            return jsonify({"error": "File too large (max 10MB)"}), 400

        options = {
            "fit": request.form.get("fit", "contain"),
        }

        result = run_async(sink_controller.paint_image(sink_id, image_data, options))

        if result.get("status") == "error":
            return jsonify(result), 400

        return jsonify(result)

    @app.route("/api/sinks/<sink_id>/paint/buffer")
    def api_sink_paint_buffer(sink_id: str) -> Any:
        """Get the current paint buffer for a sink as JSON.

        Returns pixel data that can be used to sync client state.

        Response:
        {
            "pixels": [[r,g,b], [r,g,b], ...],  // Linear array of RGB values
            "dimensions": [width, height],
            "pixel_count": N
        }
        """
        if not sink_controller:
            return jsonify({"error": "Sink controller not initialized"}), 503

        sink = controller.get_sink(sink_id)
        if not sink:
            return jsonify({"error": "Sink not found"}), 404

        # Get dimensions
        dimensions = sink_controller._get_dimensions(sink)
        if len(dimensions) >= 2:
            width, height = dimensions[0], dimensions[1]
        else:
            width = dimensions[0]
            height = 1

        pixel_count = width * height

        # Get paint buffer if exists
        buffer = sink_controller._paint_buffers.get(sink_id)
        if buffer is not None and len(buffer) == pixel_count:
            # Buffer size matches, use it
            pixels = buffer.tolist()
        elif buffer is not None:
            # Buffer size mismatch - return fresh black buffer and clear old one
            # The mismatch will be handled when painting next
            del sink_controller._paint_buffers[sink_id]
            pixels = [[0, 0, 0] for _ in range(pixel_count)]
        else:
            # Return empty/black buffer
            pixels = [[0, 0, 0] for _ in range(pixel_count)]

        return jsonify(
            {
                "pixels": pixels,
                "dimensions": [width, height],
                "pixel_count": pixel_count,
            }
        )

    @app.route("/api/sinks/<sink_id>/paint/sync", methods=["POST"])
    def api_sink_paint_sync(sink_id: str) -> Any:
        """Read actual pixel values from the device and update paint buffer."""
        if not sink_controller:
            return jsonify({"error": "Sink controller not initialized"}), 503

        result = run_async(sink_controller.read_device_pixels(sink_id))
        if result.get("status") == "error":
            return jsonify(result), 502

        return jsonify(result)

    @app.route("/api/sinks/<sink_id>/paint/info")
    def api_sink_paint_info(sink_id: str) -> Any:
        """Get sink info for painting (dimensions, pixel count, fonts)."""
        if not sink_controller:
            # Fall back to basic info from controller
            sink = controller.get_sink(sink_id)
            if not sink:
                return jsonify({"error": "Sink not found"}), 404

            props = sink.device.properties
            pixels = int(props.get("pixels", 60))
            dims = [int(d) for d in props.get("dim", str(pixels)).split("x")]
            sink_type = props.get("type", "string")

            return jsonify(
                {
                    "id": sink_id,
                    "name": sink.name,
                    "pixels": pixels,
                    "dimensions": dims,
                    "type": sink_type,
                    "is_matrix": len(dims) > 1,
                }
            )

        # Use sink controller for enhanced info
        result = run_async(sink_controller.get_paint_info(sink_id))
        if result.get("status") == "error":
            return jsonify(result), 404

        return jsonify(result)

    # ==================== API: All Sources (Physical + Virtual) ====================

    @app.route("/api/all-sources")
    def api_all_sources() -> Any:
        """List all sources (physical and virtual) for route selection."""
        sources = []

        # Add physical sources
        for s in controller.sources:
            sources.append(
                {
                    "id": s.device.id,
                    "name": s.name,
                    "type": "physical",
                    "online": s.online,
                    "properties": s.device.properties,
                }
            )

        # Add virtual sources
        if virtual_source_manager:
            for vs in virtual_source_manager.sources:
                sources.append(
                    {
                        "id": vs.id,
                        "name": vs.name,
                        "type": "virtual",
                        "online": True,  # Virtual sources are always "online"
                        "source_type": vs.source_type,
                        "running": vs.is_running,
                    }
                )

        return jsonify(sources)

    # ==================== API: Routes ====================

    def _enrich_route(route_dict: dict) -> dict:
        """Add source and sink names to route data."""
        source_id = route_dict["source_id"]
        source = controller.get_source(source_id)

        # Check if it's a virtual source
        if not source and virtual_source_manager:
            vs = virtual_source_manager.get(source_id)
            if vs:
                route_dict["source_name"] = vs.name
                route_dict["source_type"] = "virtual"
            else:
                route_dict["source_name"] = "Unknown"
                route_dict["source_type"] = "unknown"
        else:
            route_dict["source_name"] = source.name if source else "Unknown"
            route_dict["source_type"] = "physical"

        sink = controller.get_sink(route_dict["sink_id"])
        if sink:
            route_dict["sink_name"] = sink.name
        else:
            group = controller.get_sink_group(route_dict["sink_id"])
            if group:
                route_dict["sink_name"] = group.name
                route_dict["sink_type"] = "group"
            else:
                route_dict["sink_name"] = "Unknown"
        return route_dict

    @app.route("/api/routes", methods=["GET", "POST"])
    def api_routes() -> Any:
        """List or create routes."""
        if request.method == "GET":
            return jsonify([_enrich_route(r.to_dict()) for r in router.routes])

        # POST - create new route
        data = request.get_json()
        if not data:
            return jsonify({"error": "No data provided"}), 400

        required = ["name", "source_id", "sink_id"]
        for field in required:
            if field not in data:
                return jsonify({"error": f"Missing field: {field}"}), 400

        try:
            transform = None
            if "transform" in data:
                transform = RouteTransform.from_dict(data["transform"])
            mode = RouteMode(data.get("mode", "proxy"))
        except (ValueError, KeyError) as e:
            return jsonify({"error": f"Invalid route data: {e}"}), 400

        route = router.create_route(
            name=data["name"],
            source_id=data["source_id"],
            sink_id=data["sink_id"],
            mode=mode,
            transform=transform,
            enabled=data.get("enabled", True),
        )

        if route is None:
            return jsonify({"error": "Route already exists for this source/sink pair"}), 409

        return jsonify(route.to_dict()), 201

    @app.route("/api/routes/<route_id>", methods=["GET", "PUT", "DELETE"])
    def api_route(route_id: str) -> Any:
        """Get, update, or delete a route."""
        route = router.get_route(route_id)
        if not route:
            return jsonify({"error": "Route not found"}), 404

        if request.method == "GET":
            return jsonify(_enrich_route(route.to_dict()))

        if request.method == "DELETE":
            run_async(router.delete_route(route_id))
            return jsonify({"status": "ok"})

        # PUT
        data = request.get_json()
        if not data:
            return jsonify({"error": "No data provided"}), 400

        try:
            transform = None
            if "transform" in data:
                transform = RouteTransform.from_dict(data["transform"])
            mode = RouteMode(data["mode"]) if "mode" in data else None
        except (ValueError, KeyError) as e:
            return jsonify({"error": f"Invalid route data: {e}"}), 400

        route = router.update_route(
            route_id,
            name=data.get("name"),
            enabled=data.get("enabled"),
            transform=transform,
            mode=mode,
        )

        return jsonify(route.to_dict())

    @app.route("/api/routes/<route_id>/enable", methods=["POST"])
    def api_route_enable(route_id: str) -> Any:
        """Enable a route."""
        success = run_async(router.enable_route(route_id))
        if not success:
            return jsonify({"error": "Route not found"}), 404
        return jsonify({"status": "ok"})

    @app.route("/api/routes/<route_id>/disable", methods=["POST"])
    def api_route_disable(route_id: str) -> Any:
        """Disable a route."""
        success = run_async(router.disable_route(route_id))
        if not success:
            return jsonify({"error": "Route not found"}), 404
        return jsonify({"status": "ok"})

    @app.route("/api/routes/bulk-action", methods=["POST"])
    def api_routes_bulk_action() -> Any:
        """Bulk enable/disable/delete routes."""
        data = request.json
        action = data.get("action")
        ids = data.get("ids", [])

        if action not in ("enable", "disable", "delete"):
            return jsonify({"error": "Invalid action"}), 400

        results = {}
        for route_id in ids:
            try:
                route = router.get_route(route_id)
                if not route:
                    results[route_id] = "not found"
                    continue
                if action == "enable":
                    run_async(router.enable_route(route_id))
                elif action == "disable":
                    run_async(router.disable_route(route_id))
                elif action == "delete":
                    run_async(router.delete_route(route_id))
                results[route_id] = "ok"
            except Exception as e:
                results[route_id] = str(e)

        return jsonify({"status": "ok", "results": results})

    # ==================== API: System ====================

    @app.route("/api/status")
    def api_status() -> Any:
        """Get system status."""
        return jsonify(
            {
                # Same as the page footer: lets a deploy be checked from the
                # API (git_revision is None outside a git checkout).
                "version": __version__,
                "git_revision": git_revision,
                "sources": {
                    "total": len(controller.sources),
                    "online": len(controller.online_sources),
                },
                "sinks": {
                    "total": len(controller.sinks),
                    "online": len(controller.online_sinks),
                },
                "routes": {
                    "total": len(router.routes),
                    "active": len(router.active_routes),
                },
            }
        )

    @app.route("/api/discovery/refresh", methods=["POST"])
    def api_discovery_refresh() -> Any:
        """Force refresh mDNS service discovery."""
        run_async(controller.refresh_discovery())
        return jsonify({"status": "ok", "message": "Discovery refresh triggered"})

    # ==================== API: Configuration ====================

    @app.route("/api/config/export")
    def api_config_export() -> Any:
        """Export current configuration as YAML."""
        import yaml

        config = {
            "virtual_sources": virtual_source_manager.to_config() if virtual_source_manager else [],
            "scalar_sources": scalar_source_manager.to_config() if scalar_source_manager else [],
            "routes": [],
            "rules": rule_engine.to_config() if rule_engine else [],
            "sequences": sequence_manager.to_config() if sequence_manager else [],
            "sink_groups": controller.sink_group_manager.to_config(),
        }

        # Export routes
        for route in router.routes:
            route_data = {
                "name": route.name,
                "source": route.source_id,
                "sink": route.sink_id,
                "mode": route.mode.value,
                "enabled": route.enabled,
            }
            if route.transform:
                route_data["transform"] = route.transform.to_dict()
            config["routes"].append(route_data)

        yaml_content = yaml.dump(config, default_flow_style=False, sort_keys=False)
        return yaml_content, 200, {"Content-Type": "text/yaml"}

    @app.route("/api/config/virtual-sources/export")
    def api_config_vs_export() -> Any:
        """Export virtual sources configuration."""
        if not virtual_source_manager:
            return jsonify({"error": "Virtual sources not available"}), 503
        return jsonify(virtual_source_manager.to_config())

    @app.route("/api/config/rules/export")
    def api_config_rules_export() -> Any:
        """Export rules configuration."""
        if not rule_engine:
            return jsonify({"error": "Rule engine not available"}), 503
        return jsonify(rule_engine.to_config())

    # ==================== API: Sink Groups ====================

    @app.route("/api/sink-groups")
    def api_sink_groups_list() -> Any:
        """List all sink groups."""
        return jsonify([g.to_dict() for g in controller.sink_group_manager.groups])

    @app.route("/api/sink-groups", methods=["POST"])
    def api_sink_groups_create() -> Any:
        """Create a new sink group."""
        data = request.get_json()
        if not data:
            return jsonify({"error": "No data provided"}), 400

        name = data.get("name")
        if not name:
            return jsonify({"error": "Missing 'name' field"}), 400

        member_ids = data.get("members", [])
        if not isinstance(member_ids, list):
            return jsonify({"error": "members must be a list"}), 400

        reversed_flags = data.get("reversed")

        group = controller.sink_group_manager.create(
            name=name,
            member_sink_ids=member_ids,
            reversed_flags=reversed_flags,
        )

        return jsonify(group.to_dict()), 201

    @app.route("/api/sink-groups/<group_id>")
    def api_sink_group_get(group_id: str) -> Any:
        """Get a sink group."""
        group = controller.sink_group_manager.get(group_id)
        if not group:
            return jsonify({"error": "Sink group not found"}), 404
        return jsonify(group.to_dict())

    @app.route("/api/sink-groups/<group_id>", methods=["PUT"])
    def api_sink_group_update(group_id: str) -> Any:
        """Update a sink group."""
        data = request.get_json()
        if not data:
            return jsonify({"error": "No data provided"}), 400

        group = controller.sink_group_manager.update(
            group_id,
            name=data.get("name"),
            member_sink_ids=data.get("members"),
            reversed_flags=data.get("reversed"),
        )

        if not group:
            return jsonify({"error": "Sink group not found"}), 404

        # Restart routes targeting this group so they pick up new members
        for route in router.routes:
            if route.sink_id == group_id and route.enabled:
                router._pending_restarts.add(route.id)

        return jsonify(group.to_dict())

    @app.route("/api/sink-groups/<group_id>", methods=["DELETE"])
    def api_sink_group_delete(group_id: str) -> Any:
        """Delete a sink group and its routes."""
        for route in list(router.routes):
            if route.sink_id == group_id:
                run_async(router.delete_route(route.id))

        if controller.sink_group_manager.delete(group_id):
            return jsonify({"status": "ok"})
        return jsonify({"error": "Sink group not found"}), 404

    # ==================== Scenes API ====================

    @app.route("/api/scenes", methods=["GET"])
    def api_scenes_list():
        """List all saved scenes."""
        scenes = app.config["scenes"]
        return jsonify(
            [
                {"id": s_id, "name": s["name"], "description": s.get("description", "")}
                for s_id, s in scenes.items()
            ]
        )

    @app.route("/api/scenes", methods=["POST"])
    def api_scenes_create():
        """Create a new scene from current state."""
        import uuid
        import time

        data = request.json or {}
        name = data.get("name", "Untitled Scene")
        description = data.get("description", "")

        # Snapshot current state
        route_states = []
        for route in router.routes:
            route_state = {
                "route_id": route.id,
                "enabled": route.enabled,
            }
            if route.transform:
                route_state["transform"] = {
                    "brightness": route.transform.brightness,
                    "gamma": route.transform.gamma,
                    "scale_mode": (
                        route.transform.scale_mode.value
                        if hasattr(route.transform.scale_mode, "value")
                        else str(route.transform.scale_mode)
                    ),
                    "mirror_x": route.transform.mirror_x,
                    "mirror_y": route.transform.mirror_y,
                }
            route_states.append(route_state)

        vs_states = []
        if virtual_source_manager:
            for vs in virtual_source_manager.sources:
                vs_state = {
                    "id": vs.id,
                    "is_running": vs.is_running,
                }
                if hasattr(vs, "controls") and vs.controls:
                    vs_state["control_values"] = {
                        ctrl.id: vs.controls.get_value(ctrl.id) for ctrl in vs.controls.to_list()
                    }
                vs_states.append(vs_state)

        rule_states = []
        if rule_engine:
            for rule in rule_engine.rules:
                rule_states.append(
                    {
                        "id": rule.id,
                        "enabled": rule.enabled,
                    }
                )

        scene_id = str(uuid.uuid4())[:8]
        scene = {
            "name": name,
            "description": description,
            "created_at": time.time(),
            "routes": route_states,
            "virtual_sources": vs_states,
            "rules": rule_states,
        }
        app.config["scenes"][scene_id] = scene
        return jsonify({"status": "ok", "id": scene_id, "name": name})

    @app.route("/api/scenes/<scene_id>", methods=["DELETE"])
    def api_scenes_delete(scene_id: str):
        """Delete a scene."""
        if scene_id not in app.config["scenes"]:
            return jsonify({"error": "Scene not found"}), 404
        del app.config["scenes"][scene_id]
        return jsonify({"status": "ok"})

    @app.route("/api/scenes/<scene_id>/activate", methods=["POST"])
    def api_scenes_activate(scene_id: str):
        """Activate a scene: apply its saved state."""
        scene = app.config["scenes"].get(scene_id)
        if not scene:
            return jsonify({"error": "Scene not found"}), 404

        applied = {"routes": 0, "virtual_sources": 0, "rules": 0}

        # Apply route states
        for rs in scene.get("routes", []):
            route = None
            for r in router.routes:
                if r.id == rs["route_id"]:
                    route = r
                    break
            if not route:
                continue
            try:
                if rs["enabled"] and not route.enabled:
                    run_async(router.enable_route(route.id))
                elif not rs["enabled"] and route.enabled:
                    run_async(router.disable_route(route.id))
                # Apply transform if present
                if "transform" in rs and route.transform:
                    route.transform.brightness = rs["transform"].get(
                        "brightness", route.transform.brightness
                    )
                    route.transform.gamma = rs["transform"].get("gamma", route.transform.gamma)
                    route.transform.mirror_x = rs["transform"].get(
                        "mirror_x", route.transform.mirror_x
                    )
                    route.transform.mirror_y = rs["transform"].get(
                        "mirror_y", route.transform.mirror_y
                    )
                applied["routes"] += 1
            except Exception as e:
                logger.warning("Failed to apply route state for %s: %s", rs["route_id"], e)

        # Apply virtual source states
        if virtual_source_manager:
            for vs_state in scene.get("virtual_sources", []):
                vs = None
                for v in virtual_source_manager.sources:
                    if v.id == vs_state["id"]:
                        vs = v
                        break
                if not vs:
                    continue
                try:
                    if vs_state.get("is_running") and not vs.is_running:
                        run_async(virtual_source_manager.start_source(vs.id))
                    elif not vs_state.get("is_running") and vs.is_running:
                        run_async(virtual_source_manager.stop_source(vs.id))
                    if "control_values" in vs_state and hasattr(vs, "controls"):
                        for ctrl_id, value in vs_state["control_values"].items():
                            vs.controls.set_value(ctrl_id, value)
                    applied["virtual_sources"] += 1
                except Exception as e:
                    logger.warning("Failed to apply VS state for %s: %s", vs_state["id"], e)

        # Apply rule states
        if rule_engine:
            for rule_state in scene.get("rules", []):
                try:
                    if rule_state["enabled"]:
                        rule_engine.enable_rule(rule_state["id"])
                    else:
                        rule_engine.disable_rule(rule_state["id"])
                    applied["rules"] += 1
                except Exception as e:
                    logger.warning("Failed to apply rule state for %s: %s", rule_state["id"], e)

        return jsonify({"status": "ok", "applied": applied})

    @app.route("/api/config/save", methods=["POST"])
    def api_config_save() -> Any:
        """Save current configuration to file.

        Request body: {"path": "/path/to/config.yaml"} or empty for default
        Uses the config file path from startup if not specified.
        Preserves existing config settings (device, logging, web, etc.)
        and only updates the sections of what is made in the web UI: routes,
        rules, sequences, sink groups, virtual and scalar sources.
        """
        import yaml

        # Always write the server's configured config file. Never honour a
        # caller-supplied path: this endpoint is unauthenticated, and a
        # request-controlled path let any LAN client overwrite arbitrary
        # files writable by the server user.
        save_path = app.config.get("config_path")

        if not save_path:
            return jsonify({"error": "No config file configured on this controller"}), 400

        # Load existing config to preserve other settings
        existing_config: dict[str, Any] = {}
        try:
            with open(save_path) as f:
                existing_config = yaml.safe_load(f) or {}
        except FileNotFoundError:
            pass  # New file, start fresh
        except Exception as e:
            logger.warning(f"Could not read existing config: {e}")

        # Update only the sections of what is made in the web UI
        existing_config["virtual_sources"] = (
            virtual_source_manager.to_config() if virtual_source_manager else []
        )
        if scalar_source_manager:
            existing_config["scalar_sources"] = scalar_source_manager.to_config()
        existing_config["rules"] = rule_engine.to_config() if rule_engine else []
        existing_config["sequences"] = sequence_manager.to_config() if sequence_manager else []
        existing_config["sink_groups"] = controller.sink_group_manager.to_config()

        # Export routes
        existing_config["routes"] = []
        for route in router.routes:
            route_data = {
                "name": route.name,
                "source": route.source_id,
                "sink": route.sink_id,
                "mode": route.mode.value,
                "enabled": route.enabled,
            }
            if route.transform:
                route_data["transform"] = route.transform.to_dict()
            existing_config["routes"].append(route_data)

        try:
            with open(save_path, "w") as f:
                yaml.dump(existing_config, f, default_flow_style=False, sort_keys=False)
            logger.info(f"Configuration saved to {save_path}")
            return jsonify({"status": "ok", "path": save_path})
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    # ==================== API: Preview ====================

    @app.route("/api/routes/<route_id>/preview")
    def api_route_preview(route_id: str) -> Any:
        """Get LED preview for a route as SVG."""
        route = router.get_route(route_id)
        if not route:
            return jsonify({"error": "Route not found"}), 404

        # Determine dimensions from source (fall back to pixel count)
        dims = route._source_dims
        is_2d = dims is not None and len(dims) >= 2

        # Get the last frame data if available
        if route._last_frame is None:
            if is_2d:
                return _generate_led_svg_2d([], dims[0], dims[1])
            return _generate_led_svg([], 60)

        pixels = route._last_frame.tolist()
        if is_2d:
            return _generate_led_svg_2d(pixels, dims[0], dims[1])
        return _generate_led_svg(pixels, len(pixels))

    def _generate_led_svg(pixels: list, count: int) -> Any:
        """Generate an SVG visualization of LED pixels."""
        from flask import Response

        led_width = 12
        led_height = 20
        spacing = 2
        total_width = count * (led_width + spacing)

        svg_parts = [
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total_width} {led_height + 4}" '
            f'width="{min(total_width, 800)}" height="{led_height + 4}">'
        ]

        for i in range(count):
            if i < len(pixels) and len(pixels[i]) >= 3:
                r, g, b = int(pixels[i][0]), int(pixels[i][1]), int(pixels[i][2])
                color = f"rgb({r},{g},{b})"
            else:
                color = "#333"

            x = i * (led_width + spacing)
            svg_parts.append(
                f'<rect x="{x}" y="2" width="{led_width}" height="{led_height}" '
                f'rx="2" fill="{color}" stroke="#555" stroke-width="1"/>'
            )

        svg_parts.append("</svg>")
        svg_content = "".join(svg_parts)

        return Response(svg_content, mimetype="image/svg+xml")

    @app.route("/api/routes/<route_id>/frame")
    def api_route_frame(route_id: str) -> Any:
        """Get last frame data as JSON (for canvas rendering)."""
        route = router.get_route(route_id)
        if not route:
            return jsonify({"error": "Route not found"}), 404

        dims = route._source_dims or [0]
        lf = route._last_frame
        pixels = lf.tolist() if lf is not None else []

        return jsonify(
            {
                "pixels": [[int(c) for c in p] for p in pixels],
                "dimensions": list(dims),
            }
        )

    @app.route("/api/sinks/<sink_id>/preview")
    def api_sink_preview(sink_id: str) -> Any:
        """Get LED preview for a sink's paint buffer as SVG."""
        if not sink_controller:
            return jsonify({"error": "Sink controller not available"}), 503

        sink = controller.get_sink(sink_id)
        if not sink:
            return jsonify({"error": "Sink not found"}), 404

        # Get dimensions
        dimensions = sink_controller._get_dimensions(sink)
        if len(dimensions) >= 2:
            width, height = dimensions[0], dimensions[1]
        else:
            width = dimensions[0]
            height = 1

        # Get paint buffer if exists and size matches
        pixel_count = width * height
        buffer = sink_controller._paint_buffers.get(sink_id)
        if buffer is not None and len(buffer) == pixel_count:
            pixels = buffer
        else:
            # Return empty preview if no buffer or size mismatch
            pixels = []

        return _generate_led_svg_2d(pixels, width, height)

    def _generate_led_svg_2d(pixels: list, width: int, height: int) -> Any:
        """Generate an SVG visualization of LED pixels in 2D grid."""
        from flask import Response

        led_size = 10
        spacing = 1
        total_width = width * (led_size + spacing)
        total_height = height * (led_size + spacing)

        svg_parts = [
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total_width} {total_height}" '
            f'width="{min(total_width, 800)}" height="{min(total_height, 400)}" '
            f'style="background: #111;">'
        ]

        for y in range(height):
            for x in range(width):
                idx = y * width + x
                if idx < len(pixels) and len(pixels[idx]) >= 3:
                    r, g, b = int(pixels[idx][0]), int(pixels[idx][1]), int(pixels[idx][2])
                    color = f"rgb({r},{g},{b})"
                else:
                    color = "#222"

                px = x * (led_size + spacing)
                py = y * (led_size + spacing)
                svg_parts.append(
                    f'<rect x="{px}" y="{py}" width="{led_size}" height="{led_size}" '
                    f'fill="{color}"/>'
                )

        svg_parts.append("</svg>")
        svg_content = "".join(svg_parts)

        return Response(svg_content, mimetype="image/svg+xml")

    @app.route("/preview")
    def preview_page() -> str:
        """Live LED preview page."""
        return render_template(
            "preview.html",
            routes=router.routes,
            sources=controller.sources,
            sinks=controller.sinks,
            virtual_sources=virtual_source_manager.to_list() if virtual_source_manager else [],
        )

    # ==================== API: Virtual Sources ====================

    @app.route("/api/virtual-sources")
    def api_virtual_sources_list() -> Any:
        """List all virtual sources."""
        if not virtual_source_manager:
            return jsonify({"error": "Virtual sources not available"}), 503
        return jsonify(virtual_source_manager.to_list())

    @app.route("/api/virtual-sources/types")
    def api_virtual_source_types() -> Any:
        """List available virtual source types."""
        # Categorization mapping
        matrix_patterns = {
            "grid",
            "corners",
            "sweep",
            "checkerboard",
            "pixel_index",
            "coordinates",
            "test_card",
        }
        media_sources = {"image"}
        visualizers = {"bar_graph", "multi_bar", "vu_meter"}
        monitors = {"system_monitor", "cpu_cores"}
        effects = {"flakey_power", "failing_bulb", "lightning"}

        types = []
        for type_name, type_class in VIRTUAL_SOURCE_TYPES.items():
            if type_name in matrix_patterns:
                category = "matrix_pattern"
            elif type_name in media_sources:
                category = "media"
            elif type_name in visualizers:
                category = "visualizer"
            elif type_name in monitors:
                category = "monitor"
            elif type_name in effects:
                category = "effect"
            else:
                category = "pattern"

            # Get description from docstring if available
            description = ""
            if type_class.__doc__:
                description = type_class.__doc__.split("\n")[0].strip()

            types.append(
                {
                    "type": type_name,
                    "name": type_name.replace("_", " ").title(),
                    "category": category,
                    "description": description,
                }
            )
        return jsonify(types)

    @app.route("/api/virtual-sources", methods=["POST"])
    def api_virtual_sources_create() -> Any:
        """Create a new virtual source."""
        if not virtual_source_manager:
            return jsonify({"error": "Virtual sources not available"}), 503

        data = request.get_json()
        if not data:
            return jsonify({"error": "No data provided"}), 400

        source_type = data.get("type")
        if not source_type:
            return jsonify({"error": "Missing 'type' field"}), 400

        if source_type not in VIRTUAL_SOURCE_TYPES:
            return jsonify({"error": f"Unknown source type: {source_type}"}), 400

        try:
            dims = _coerce_dimensions(data.get("output_dimensions", [60]))
            rate = _coerce_frame_rate(data.get("frame_rate", 30.0))
        except ValueError as e:
            return jsonify({"error": str(e)}), 400

        source = virtual_source_manager.create(
            source_type=source_type,
            name=data.get("name"),
            output_dimensions=dims,
            frame_rate=rate,
            adaptive_dimensions=data.get("adaptive_dimensions", False),
            enabled=data.get("enabled", True),
            control_values=data.get("control_values", {}),
        )

        if source:
            return jsonify(source.to_dict()), 201
        return jsonify({"error": "Failed to create virtual source"}), 500

    @app.route("/api/virtual-sources/<source_id>")
    def api_virtual_source_get(source_id: str) -> Any:
        """Get a virtual source."""
        if not virtual_source_manager:
            return jsonify({"error": "Virtual sources not available"}), 503

        source = virtual_source_manager.get(source_id)
        if not source:
            return jsonify({"error": "Virtual source not found"}), 404
        return jsonify(source.to_dict())

    @app.route("/api/virtual-sources/<source_id>", methods=["PUT"])
    def api_virtual_source_update(source_id: str) -> Any:
        """Update a virtual source."""
        if not virtual_source_manager:
            return jsonify({"error": "Virtual sources not available"}), 503

        source = virtual_source_manager.get(source_id)
        if not source:
            return jsonify({"error": "Virtual source not found"}), 404

        data = request.get_json()
        if not data:
            return jsonify({"error": "No data provided"}), 400

        # Update name if provided
        if "name" in data:
            source.config.name = data["name"]

        # Update dimensions (requires restart if running)
        needs_restart = False
        try:
            if "output_dimensions" in data:
                source.config.output_dimensions = _coerce_dimensions(data["output_dimensions"])
                source.config._clamp_dimensions()
                needs_restart = True

            # Update frame rate
            if "frame_rate" in data:
                source.config.frame_rate = _coerce_frame_rate(data["frame_rate"])
                needs_restart = True
        except ValueError as e:
            return jsonify({"error": str(e)}), 400

        # Update enabled state
        if "enabled" in data:
            source.config.enabled = data["enabled"]
            if data["enabled"] and not source.is_running:
                source.start()
            elif not data["enabled"] and source.is_running:
                source.stop()
                needs_restart = False

        # Update control values
        if "control_values" in data:
            for control_id, value in data["control_values"].items():
                source.set_control(control_id, value)

        # Restart if dimensions or frame rate changed while running
        if needs_restart and source.is_running:
            source.stop()
            source.start()

        # Restart any routes using this VS so they pick up new dimensions
        if needs_restart:
            for route in router.routes:
                if route.source_id == source_id and route.enabled:
                    router._pending_restarts.add(route.id)

        return jsonify(source.to_dict())

    @app.route("/api/virtual-sources/<source_id>", methods=["DELETE"])
    def api_virtual_source_delete(source_id: str) -> Any:
        """Delete a virtual source."""
        if not virtual_source_manager:
            return jsonify({"error": "Virtual sources not available"}), 503

        if virtual_source_manager.remove(source_id):
            # Delete routes that used this source
            for route in list(router.routes):
                if route.source_id == source_id:
                    run_async(router.delete_route(route.id))
            return jsonify({"status": "ok"})
        return jsonify({"error": "Virtual source not found"}), 404

    @app.route("/api/virtual-sources/<source_id>/controls", methods=["GET", "PUT"])
    def api_virtual_source_controls(source_id: str) -> Any:
        """Get or set virtual source controls."""
        if not virtual_source_manager:
            return jsonify({"error": "Virtual sources not available"}), 503

        source = virtual_source_manager.get(source_id)
        if not source:
            return jsonify({"error": "Virtual source not found"}), 404

        if request.method == "GET":
            return jsonify(source.controls.get_values())

        # PUT
        values = request.get_json()
        if not values:
            return jsonify({"error": "No values provided"}), 400

        results = {}
        for control_id, value in values.items():
            success = source.set_control(control_id, value)
            results[control_id] = "ok" if success else "error"

        return jsonify({"status": "ok", "results": results})

    @app.route("/api/virtual-sources/<source_id>/data", methods=["POST"])
    def api_virtual_source_data(source_id: str) -> Any:
        """Push data to a virtual source (for visualizers)."""
        if not virtual_source_manager:
            return jsonify({"error": "Virtual sources not available"}), 503

        source = virtual_source_manager.get(source_id)
        if not source:
            return jsonify({"error": "Virtual source not found"}), 404

        data = request.get_json()
        if data is None:
            return jsonify({"error": "No data provided"}), 400

        source.set_data(data)
        return jsonify({"status": "ok"})

    @app.route("/api/virtual-sources/<source_id>/image", methods=["POST"])
    def api_virtual_source_image(source_id: str) -> Any:
        """Upload an image to an image virtual source.

        Accepts multipart form data with:
        - file: Image file (png, jpg, jpeg, bmp, webp, gif)
        Or JSON with:
        - path: Filesystem path to an image file
        """
        if not virtual_source_manager:
            return jsonify({"error": "Virtual sources not available"}), 503

        source = virtual_source_manager.get(source_id)
        if not source:
            return jsonify({"error": "Virtual source not found"}), 404

        from ltp_controller.virtual_sources.image_source import ImageSource

        if not isinstance(source, ImageSource):
            return jsonify({"error": "Source is not an image source"}), 400

        # Handle file upload
        if "file" in request.files:
            file = request.files["file"]
            if not file.filename:
                return jsonify({"error": "No file selected"}), 400

            image_data = file.read()
            if source.load_image_bytes(image_data):
                return jsonify(
                    {
                        "status": "ok",
                        "image": source.to_dict().get("image_info", {}),
                    }
                )
            return jsonify({"error": "Failed to load image"}), 400

        # Handle JSON path
        data = request.get_json(silent=True)
        if data and "path" in data:
            if source._load_image_file(data["path"]):
                return jsonify(
                    {
                        "status": "ok",
                        "image": source.to_dict().get("image_info", {}),
                    }
                )
            return jsonify({"error": f"Failed to load image from path: {data['path']}"}), 400

        return jsonify({"error": "No file or path provided"}), 400

    @app.route("/api/virtual-sources/<source_id>/start", methods=["POST"])
    def api_virtual_source_start(source_id: str) -> Any:
        """Start a virtual source."""
        if not virtual_source_manager:
            return jsonify({"error": "Virtual sources not available"}), 503

        source = virtual_source_manager.get(source_id)
        if not source:
            return jsonify({"error": "Virtual source not found"}), 404

        source.start()
        return jsonify({"status": "ok"})

    @app.route("/api/virtual-sources/<source_id>/stop", methods=["POST"])
    def api_virtual_source_stop(source_id: str) -> Any:
        """Stop a virtual source."""
        if not virtual_source_manager:
            return jsonify({"error": "Virtual sources not available"}), 503

        source = virtual_source_manager.get(source_id)
        if not source:
            return jsonify({"error": "Virtual source not found"}), 404

        source.stop()
        return jsonify({"status": "ok"})

    @app.route("/api/virtual-sources/<source_id>/preview")
    def api_virtual_source_preview(source_id: str) -> Any:
        """Get preview of virtual source output as SVG."""
        if not virtual_source_manager:
            return jsonify({"error": "Virtual sources not available"}), 503

        source = virtual_source_manager.get(source_id)
        if not source:
            return jsonify({"error": "Virtual source not found"}), 404

        # Get dimensions
        dims = source.config.output_dimensions
        if len(dims) >= 2:
            width, height = dims[0], dims[1]
        else:
            width = dims[0]
            height = 1

        # Render a frame with all transforms (speed, reverse, brightness, mirror).
        # Marshal onto the event-loop thread: stateful sources mutate shared
        # animation buffers in render_frame(), and the router renders the same
        # instance on the loop thread. Running both concurrently corrupts that
        # state; on the loop thread they serialize.
        num_pixels = width * height
        try:
            frame = run_on_loop(source.render_frame, num_pixels)
            pixels = frame.tolist() if hasattr(frame, "tolist") else list(frame)
        except Exception:
            # Return empty preview on error
            pixels = []

        return _generate_led_svg_2d(pixels, width, height)

    @app.route("/api/virtual-sources/<source_id>/source-image")
    def api_virtual_source_image_get(source_id: str) -> Any:
        """Get the full source image as JPEG for image sources.

        Returns the loaded image scaled to a reasonable preview size.
        Also returns viewport info as custom headers.
        """
        from flask import Response

        if not virtual_source_manager:
            return jsonify({"error": "Virtual sources not available"}), 503

        source = virtual_source_manager.get(source_id)
        if not source:
            return jsonify({"error": "Virtual source not found"}), 404

        from ltp_controller.virtual_sources.image_source import ImageSource

        if not isinstance(source, ImageSource) or source._image is None:
            # Return a 1x1 transparent pixel
            return Response(
                b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
                b"\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00"
                b"\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00"
                b"\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82",
                mimetype="image/png",
            )

        import io
        from PIL import Image as PILImage

        # Scale image to reasonable preview size (max 400px wide)
        img = PILImage.fromarray(source._image)
        max_preview = 400
        if img.width > max_preview:
            scale = max_preview / img.width
            img = img.resize(
                (max_preview, max(1, int(img.height * scale))),
                PILImage.LANCZOS,
            )

        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=80)
        buf.seek(0)

        resp = Response(buf.read(), mimetype="image/jpeg")
        # Pass image and viewport info as headers for the JS overlay
        resp.headers["X-Image-Width"] = str(source._image_width)
        resp.headers["X-Image-Height"] = str(source._image_height)
        resp.headers["X-Preview-Width"] = str(img.width)
        resp.headers["X-Preview-Height"] = str(img.height)
        return resp

    @app.route("/api/virtual-sources/<source_id>/viewport")
    def api_virtual_source_viewport(source_id: str) -> Any:
        """Get current viewport rectangle in image coordinates."""
        if not virtual_source_manager:
            return jsonify({"error": "Virtual sources not available"}), 503

        source = virtual_source_manager.get(source_id)
        if not source:
            return jsonify({"error": "Virtual source not found"}), 404

        from ltp_controller.virtual_sources.image_source import ImageSource

        if not isinstance(source, ImageSource) or source._image is None:
            return jsonify({"error": "No image loaded"}), 400

        vp_x, vp_y, vp_w, vp_h = source.get_viewport_rect()

        return jsonify(
            {
                "image_width": source._image_width,
                "image_height": source._image_height,
                "viewport_x": vp_x,
                "viewport_y": vp_y,
                "viewport_width": vp_w,
                "viewport_height": vp_h,
                "zoom": source.get_control("zoom"),
                "pan_mode": source.get_control("pan_mode"),
            }
        )

    # ==================== Page: Scalar Sources ====================

    @app.route("/scalar-sources")
    def scalar_sources_page() -> str:
        """Scalar sources (sensors) management page."""
        return render_template(
            "scalar_sources.html",
            scalar_sources=scalar_source_manager.all() if scalar_source_manager else [],
        )

    # ==================== API: Scalar Sources ====================

    @app.route("/api/scalar-sources")
    def api_scalar_sources_list() -> Any:
        """List all scalar sources."""
        if not scalar_source_manager:
            return jsonify({"error": "Scalar sources not available"}), 503
        return jsonify(scalar_source_manager.to_list())

    @app.route("/api/scalar-sources/types")
    def api_scalar_source_types() -> Any:
        """List available scalar source types."""
        types = []
        for type_name, type_class in SCALAR_SOURCE_TYPES.items():
            types.append(
                {
                    "type": type_name,
                    "name": type_name.replace("_", " ").title(),
                    "description": type_class.__doc__.split("\n")[0] if type_class.__doc__ else "",
                }
            )
        return jsonify(types)

    @app.route("/api/scalar-sources", methods=["POST"])
    def api_scalar_sources_create() -> Any:
        """Create a new scalar source."""
        if not scalar_source_manager:
            return jsonify({"error": "Scalar sources not available"}), 503

        data = request.get_json()
        if not data:
            return jsonify({"error": "No data provided"}), 400

        source_type = data.get("type")
        if not source_type:
            return jsonify({"error": "Missing 'type' field"}), 400

        if source_type not in SCALAR_SOURCE_TYPES:
            return jsonify({"error": f"Unknown source type: {source_type}"}), 400

        from ltp_controller.scalar_sources import ScalarSourceConfig

        config = ScalarSourceConfig(
            name=data.get("name", f"{source_type.replace('_', ' ').title()} Source"),
            description=data.get("description", ""),
            sample_rate=data.get("sample_rate", 1.0),
            enabled=data.get("enabled", True),
        )

        source_class = SCALAR_SOURCE_TYPES[source_type]
        source = source_class(config)
        scalar_source_manager.add(source)

        # Start if enabled
        if config.enabled:
            run_async(source.start())

        return jsonify(source.to_dict()), 201

    @app.route("/api/scalar-sources/<source_id>")
    def api_scalar_source_get(source_id: str) -> Any:
        """Get a scalar source."""
        if not scalar_source_manager:
            return jsonify({"error": "Scalar sources not available"}), 503

        source = scalar_source_manager.get(source_id)
        if not source:
            return jsonify({"error": "Scalar source not found"}), 404
        return jsonify(source.to_dict())

    @app.route("/api/scalar-sources/<source_id>", methods=["DELETE"])
    def api_scalar_source_delete(source_id: str) -> Any:
        """Delete a scalar source."""
        if not scalar_source_manager:
            return jsonify({"error": "Scalar sources not available"}), 503

        source = scalar_source_manager.get(source_id)
        if not source:
            return jsonify({"error": "Scalar source not found"}), 404

        # Stop if running
        if source.is_running:
            run_async(source.stop())

        scalar_source_manager.remove(source_id)
        return jsonify({"status": "ok"})

    @app.route("/api/scalar-sources/<source_id>/controls", methods=["GET", "PUT"])
    def api_scalar_source_controls(source_id: str) -> Any:
        """Get or set scalar source controls."""
        if not scalar_source_manager:
            return jsonify({"error": "Scalar sources not available"}), 503

        source = scalar_source_manager.get(source_id)
        if not source:
            return jsonify({"error": "Scalar source not found"}), 404

        if request.method == "GET":
            return jsonify(source.controls.get_values())

        # PUT
        values = request.get_json()
        if not values:
            return jsonify({"error": "No values provided"}), 400

        results = {}
        for control_id, value in values.items():
            try:
                source.set_control(control_id, value)
                results[control_id] = "ok"
            except Exception:
                results[control_id] = "error"

        return jsonify({"status": "ok", "results": results})

    @app.route("/api/scalar-sources/<source_id>/sample")
    def api_scalar_source_sample(source_id: str) -> Any:
        """Get current sample from scalar source."""
        if not scalar_source_manager:
            return jsonify({"error": "Scalar sources not available"}), 503

        source = scalar_source_manager.get(source_id)
        if not source:
            return jsonify({"error": "Scalar source not found"}), 404

        sample = source.sample()
        return jsonify(
            {
                "values": sample.tolist(),
                "channels": [ch.model_dump() for ch in source.channels],
                "channel_arrays": [arr.model_dump() for arr in source.channel_arrays],
            }
        )

    @app.route("/api/scalar-sources/<source_id>/start", methods=["POST"])
    def api_scalar_source_start(source_id: str) -> Any:
        """Start a scalar source."""
        if not scalar_source_manager:
            return jsonify({"error": "Scalar sources not available"}), 503

        source = scalar_source_manager.get(source_id)
        if not source:
            return jsonify({"error": "Scalar source not found"}), 404

        run_async(source.start())
        return jsonify({"status": "ok"})

    @app.route("/api/scalar-sources/<source_id>/stop", methods=["POST"])
    def api_scalar_source_stop(source_id: str) -> Any:
        """Stop a scalar source."""
        if not scalar_source_manager:
            return jsonify({"error": "Scalar sources not available"}), 503

        source = scalar_source_manager.get(source_id)
        if not source:
            return jsonify({"error": "Scalar source not found"}), 404

        run_async(source.stop())
        return jsonify({"status": "ok"})

    # ==================== Page: Rules ====================

    @app.route("/rules")
    def rules_page() -> str:
        """Rules management page."""
        # Serialize objects to dicts for JSON in template
        sinks_data = [{"id": s.id, "name": s.name} for s in controller.sinks]
        # Rules can fire on inputs of sinks and of sources.
        input_devices = {
            "sinks": sinks_data,
            "sources": [{"id": s.id, "name": s.name} for s in controller.sources],
        }
        device_names = {d["id"]: d["name"] for d in input_devices["sinks"] + input_devices["sources"]}
        routes_data = [{"id": r.id, "name": r.name} for r in router.routes]
        vs_data = [
            {"id": vs.id, "name": vs.name}
            for vs in (virtual_source_manager.sources if virtual_source_manager else [])
        ]
        seq_data = [
            {"id": s.id, "name": s.name}
            for s in (sequence_manager.sequences if sequence_manager else [])
        ]

        # For showing rules in words: any id a trigger or action names, and
        # each device's input names, as far as they are known.
        group_data = [
            {"id": g.id, "name": g.name} for g in list(controller.sink_group_manager.groups)
        ]
        names = {
            d["id"]: d["name"]
            for d in group_data + routes_data + vs_data + seq_data
        }
        names.update(device_names)
        input_names = {
            device_id: {inp.input_id: inp.name for inp in inputs}
            for device_id, inputs in (input_manager.get_all_inputs() if input_manager else {}).items()
        }

        return render_template(
            "rules.html",
            rules=rule_engine.rules if rule_engine else [],
            sinks=sinks_data,
            input_devices=input_devices,
            device_names=device_names,
            names=names,
            input_names=input_names,
            routes=routes_data,
            virtual_sources=vs_data,
            sequences=seq_data,
            # Today's sunrise and sunset as computed, or None with no location
            # set. The times are shown to anyone who can see this page; the
            # coordinates they come from are not (they are on /settings).
            sun_today=rule_engine.sun_today() if rule_engine else None,
        )

    # ==================== Settings ====================

    def _setting_values() -> dict[str, Any]:
        """The editable settings as they are now, by their key in the file."""
        location = rule_engine.location if rule_engine else None
        return {
            "location": (
                {"latitude": location[0], "longitude": location[1]} if location else None
            )
        }

    def _apply_setting(key: str, value: dict[str, Any] | None) -> None:
        """Make a changed setting take effect in the running controller."""
        if key == "location":
            if not rule_engine:
                raise ValueError("the rule engine is not available")
            rule_engine.set_location(read_location(value))

    @app.route("/settings")
    def settings_page() -> str:
        """The controller's settings (admin-only, see the policy table)."""
        return render_template(
            "settings.html",
            editable=list(EDITABLE.values()),
            values=_setting_values(),
            running=running_settings or [],
            config_path=config_path,
            sun_today=rule_engine.sun_today() if rule_engine else None,
        )

    @app.route("/api/settings")
    def api_settings_get() -> Any:
        """The editable settings and whether changes to them can be saved."""
        return jsonify({"settings": _setting_values(), "config_file": bool(config_path)})

    @app.route("/api/settings", methods=["PUT"])
    def api_settings_put() -> Any:
        """Change editable settings: {"location": {"latitude": .., "longitude": ..}},
        or null to clear one.

        A change takes effect at once and is written to the config file in
        the same step, touching only that setting's own key. With no config
        file, or one that cannot be written, the change still holds until
        the next restart and the reply says it was not saved.
        """
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not data:
            return jsonify({"error": "No settings given"}), 400
        try:
            unknown = sorted(set(data) - set(EDITABLE))
            if unknown:
                raise ValueError(f"'{unknown[0]}' is not a setting that can be changed here")
            # Everything is checked before anything is changed.
            checked = {key: EDITABLE[key].read(raw) for key, raw in data.items()}
            for key, value in checked.items():
                _apply_setting(key, value)
        except ValueError as e:
            return jsonify({"error": f"Invalid setting: {e}"}), 400

        reply: dict[str, Any] = {"status": "ok", "settings": _setting_values(), "saved": False}
        if not config_path:
            reply["note"] = (
                "Applied. The controller was started without a config file, "
                "so this holds until it restarts."
            )
            return jsonify(reply)
        try:
            for key, value in checked.items():
                write_setting(config_path, key, value)
            reply["saved"] = True
        except (OSError, ValueError) as e:
            logger.warning(f"Setting not saved: {e}")
            reply["note"] = f"Applied, but not saved to the config file: {e}"
        return jsonify(reply)

    # ==================== API: Inputs ====================

    def _input_device(device_id: str) -> tuple[str, Any] | None:
        """("sink" | "source", state) for a device that may have inputs."""
        sink = controller.get_sink(device_id)
        if sink:
            return "sink", sink
        source = controller.get_source(device_id)
        if source:
            return "source", source
        return None

    @app.route("/api/inputs")
    def api_inputs() -> Any:
        """Get all inputs grouped by device (sinks and sources)."""
        if not input_manager:
            return jsonify({"error": "Input manager not available"}), 503

        result = {}
        for device_id, inputs in input_manager.get_all_inputs().items():
            found = _input_device(device_id)
            kind, name = (found[0], found[1].name) if found else ("unknown", device_id)
            result[device_id] = {
                "device_id": device_id,
                "device_kind": kind,
                "device_name": name,
                # The sink_* names predate source inputs; kept for old clients.
                "sink_id": device_id,
                "sink_name": name,
                "connected": input_manager.is_connected(device_id),
                "inputs": [inp.to_dict() for inp in inputs],
            }

        return jsonify(result)

    @app.route("/api/devices/<device_id>/inputs")
    def api_device_inputs(device_id: str) -> Any:
        """Get inputs for a sink or a source."""
        if not input_manager:
            return jsonify({"error": "Input manager not available"}), 503

        found = _input_device(device_id)
        if not found:
            return jsonify({"error": "Device not found"}), 404
        kind, device = found
        inputs = input_manager.get_inputs_for_device(device_id)
        return jsonify(
            {
                "device_id": device_id,
                "device_kind": kind,
                "device_name": device.name,
                "connected": input_manager.is_connected(device_id),
                "inputs": [inp.to_dict() for inp in inputs],
            }
        )

    @app.route("/api/sinks/<sink_id>/inputs")
    def api_sink_inputs(sink_id: str) -> Any:
        """Get inputs for a specific sink."""
        if not input_manager:
            return jsonify({"error": "Input manager not available"}), 503

        sink = controller.get_sink(sink_id)
        if not sink:
            return jsonify({"error": "Sink not found"}), 404

        inputs = input_manager.get_inputs_for_sink(sink_id)
        return jsonify(
            {
                "sink_id": sink_id,
                "sink_name": sink.name,
                "connected": input_manager.is_connected_to_sink(sink_id),
                "inputs": [inp.to_dict() for inp in inputs],
            }
        )

    @app.route("/api/sinks/<sink_id>/available-controls")
    def api_sink_available_controls(sink_id: str) -> Any:
        """Get available controls for a sink (for rule creation).

        Returns the list of controls exposed by the sink, including both
        local controls and hardware controls.
        """
        sink = controller.get_sink(sink_id)
        if not sink:
            return jsonify({"error": "Sink not found"}), 404

        controls = sink.controls or []
        return jsonify(
            {
                "sink_id": sink_id,
                "sink_name": sink.name,
                "controls": controls,
            }
        )

    # ==================== API: Rules ====================

    def _rule_json(rule: Any) -> dict[str, Any]:
        """A rule as the API gives it: what is saved, plus `status`, how the
        rule stands now (RuleEngine.rule_status). The status is added here
        and not by Rule.to_dict, so it never reaches controller.yaml."""
        data: dict[str, Any] = rule.to_dict()
        data["status"] = (rule_engine.rule_status(rule.id) if rule_engine else None) or {}
        return data

    def _window_from(data: Any) -> TimeWindow | None:
        """A rule's `during` from a request: absent, null or {} is no window."""
        return TimeWindow.from_dict(data) if data else None

    @app.route("/api/rules")
    def api_rules_list() -> Any:
        """List all rules."""
        if not rule_engine:
            return jsonify({"error": "Rule engine not available"}), 503
        return jsonify([_rule_json(r) for r in rule_engine.rules])

    @app.route("/api/rules", methods=["POST"])
    def api_rules_create() -> Any:
        """Create a new rule."""
        if not rule_engine:
            return jsonify({"error": "Rule engine not available"}), 503

        data = request.get_json()
        if not data:
            return jsonify({"error": "No data provided"}), 400

        # Validate required fields
        if "name" not in data:
            return jsonify({"error": "Missing 'name' field"}), 400
        if "trigger" not in data:
            return jsonify({"error": "Missing 'trigger' field"}), 400
        if "actions" not in data or not data["actions"]:
            return jsonify({"error": "Missing or empty 'actions' field"}), 400

        try:
            # Parse trigger. Trigger.from_dict handles both input triggers
            # (sink_id/input_id/comparison/value) and schedule triggers
            # (cron/jitter_minutes/days); building Trigger(...) by hand here
            # assumed input fields and KeyError'd on every schedule rule.
            trigger = Trigger.from_dict(data["trigger"])

            # Parse actions
            actions = [Action.from_dict(action_data) for action_data in data["actions"]]
            exit_actions = [Action.from_dict(a) for a in data.get("exit_actions") or []]

            # Create rule. The engine validates it (a release on the wrong
            # side, a window with equal bounds, ...): a ValueError is a 400.
            rule = rule_engine.create_rule(
                name=data["name"],
                trigger=trigger,
                actions=actions,
                enabled=data.get("enabled", True),
                exit_actions=exit_actions,
                during=_window_from(data.get("during")),
            )

            return jsonify(_rule_json(rule)), 201

        except (KeyError, ValueError, TypeError) as e:
            return jsonify({"error": f"Invalid data: {e}"}), 400

    @app.route("/api/rules/<rule_id>")
    def api_rule_get(rule_id: str) -> Any:
        """Get a specific rule."""
        if not rule_engine:
            return jsonify({"error": "Rule engine not available"}), 503

        rule = rule_engine.get_rule(rule_id)
        if not rule:
            return jsonify({"error": "Rule not found"}), 404

        return jsonify(_rule_json(rule))

    @app.route("/api/rules/<rule_id>", methods=["PUT"])
    def api_rule_update(rule_id: str) -> Any:
        """Update a rule."""
        if not rule_engine:
            return jsonify({"error": "Rule engine not available"}), 503

        rule = rule_engine.get_rule(rule_id)
        if not rule:
            return jsonify({"error": "Rule not found"}), 404

        data = request.get_json()
        if not data:
            return jsonify({"error": "No data provided"}), 400

        try:
            # Parse optional trigger (see api_rules_create for why from_dict).
            trigger = None
            if "trigger" in data:
                trigger = Trigger.from_dict(data["trigger"])

            # Parse optional actions
            actions = None
            if "actions" in data:
                actions = [Action.from_dict(action_data) for action_data in data["actions"]]
            exit_actions = None
            if "exit_actions" in data:
                exit_actions = [Action.from_dict(a) for a in data["exit_actions"] or []]

            # Update rule. A key that is absent leaves that part as it is;
            # "during": null removes the window.
            updated_rule = rule_engine.update_rule(
                rule_id,
                name=data.get("name"),
                trigger=trigger,
                actions=actions,
                enabled=data.get("enabled"),
                exit_actions=exit_actions,
                during=_window_from(data["during"]) if "during" in data else KEEP,
            )

            return jsonify(_rule_json(updated_rule))

        except (KeyError, ValueError, TypeError) as e:
            return jsonify({"error": f"Invalid data: {e}"}), 400

    @app.route("/api/rules/<rule_id>", methods=["DELETE"])
    def api_rule_delete(rule_id: str) -> Any:
        """Delete a rule."""
        if not rule_engine:
            return jsonify({"error": "Rule engine not available"}), 503

        if rule_engine.delete_rule(rule_id):
            return jsonify({"status": "ok"})
        return jsonify({"error": "Rule not found"}), 404

    @app.route("/api/rules/<rule_id>/enable", methods=["POST"])
    def api_rule_enable(rule_id: str) -> Any:
        """Enable a rule."""
        if not rule_engine:
            return jsonify({"error": "Rule engine not available"}), 503

        if rule_engine.enable_rule(rule_id):
            return jsonify({"status": "ok"})
        return jsonify({"error": "Rule not found"}), 404

    @app.route("/api/rules/<rule_id>/disable", methods=["POST"])
    def api_rule_disable(rule_id: str) -> Any:
        """Disable a rule."""
        if not rule_engine:
            return jsonify({"error": "Rule engine not available"}), 503

        if rule_engine.disable_rule(rule_id):
            return jsonify({"status": "ok"})
        return jsonify({"error": "Rule not found"}), 404

    @app.route("/api/rules/bulk-action", methods=["POST"])
    def api_rules_bulk_action() -> Any:
        """Bulk enable/disable/delete rules."""
        if not rule_engine:
            return jsonify({"error": "Rule engine not available"}), 503

        data = request.json
        action = data.get("action")
        ids = data.get("ids", [])

        if action not in ("enable", "disable", "delete"):
            return jsonify({"error": "Invalid action"}), 400

        results = {}
        for rule_id in ids:
            try:
                if action == "enable":
                    rule_engine.enable_rule(rule_id)
                    results[rule_id] = "ok"
                elif action == "disable":
                    rule_engine.disable_rule(rule_id)
                    results[rule_id] = "ok"
                elif action == "delete":
                    rule_engine.delete_rule(rule_id)
                    results[rule_id] = "ok"
            except Exception as e:
                results[rule_id] = str(e)

        return jsonify({"status": "ok", "results": results})

    @app.route("/api/rules/action-types")
    def api_rule_action_types() -> Any:
        """List available action types."""
        return jsonify(
            [{"type": t.value, "name": t.name.replace("_", " ").title()} for t in ActionType]
        )

    @app.route("/api/rules/trigger-types")
    def api_rule_trigger_types() -> Any:
        """List available trigger types."""
        return jsonify(
            [{"type": t.value, "name": t.name.replace("_", " ").title()} for t in TriggerType]
        )

    @app.route("/api/rules/comparison-ops")
    def api_rule_comparison_ops() -> Any:
        """List available comparison operators."""
        return jsonify(
            [{"value": c.value, "name": c.name.replace("_", " ").title()} for c in ComparisonOp]
        )

    # ==================== Sequence API ====================

    @app.route("/api/sequences")
    def api_sequences_list() -> Any:
        """List all sequences."""
        if not sequence_manager:
            return jsonify([])
        return jsonify([s.to_dict() for s in sequence_manager.sequences])

    @app.route("/api/sequences", methods=["POST"])
    def api_sequences_create() -> Any:
        """Create a new sequence."""
        if not sequence_manager:
            return jsonify({"error": "Sequences not available"}), 503
        data = request.get_json()
        if not data or not data.get("name"):
            return jsonify({"error": "Name required"}), 400

        steps = []
        for s in data.get("steps", []):
            try:
                steps.append(SequenceStep.from_dict(s))
            except Exception as e:
                return jsonify({"error": f"Invalid step: {e}"}), 400

        seq = run_on_loop(
            sequence_manager.create,
            name=data["name"],
            steps=steps,
            enabled=data.get("enabled", True),
            loop=data.get("loop", False),
        )
        return jsonify(seq.to_dict()), 201

    @app.route("/api/sequences/<seq_id>")
    def api_sequence_get(seq_id: str) -> Any:
        """Get a sequence."""
        if not sequence_manager:
            return jsonify({"error": "Sequences not available"}), 503
        seq = sequence_manager.get(seq_id)
        if not seq:
            return jsonify({"error": "Not found"}), 404
        return jsonify(seq.to_dict())

    @app.route("/api/sequences/<seq_id>", methods=["PUT"])
    def api_sequence_update(seq_id: str) -> Any:
        """Update a sequence."""
        if not sequence_manager:
            return jsonify({"error": "Sequences not available"}), 503
        data = request.get_json()
        if not data:
            return jsonify({"error": "No data"}), 400

        steps = None
        if "steps" in data:
            steps = []
            for s in data["steps"]:
                try:
                    steps.append(SequenceStep.from_dict(s))
                except Exception as e:
                    return jsonify({"error": f"Invalid step: {e}"}), 400

        seq = run_on_loop(
            sequence_manager.update,
            seq_id,
            name=data.get("name"),
            steps=steps,
            enabled=data.get("enabled"),
            loop=data.get("loop"),
        )
        if not seq:
            return jsonify({"error": "Not found"}), 404
        return jsonify(seq.to_dict())

    @app.route("/api/sequences/<seq_id>", methods=["DELETE"])
    def api_sequence_delete(seq_id: str) -> Any:
        """Delete a sequence."""
        if not sequence_manager:
            return jsonify({"error": "Sequences not available"}), 503
        if run_on_loop(sequence_manager.delete, seq_id):
            return jsonify({"status": "ok"})
        return jsonify({"error": "Not found"}), 404

    @app.route("/api/sequences/<seq_id>/start", methods=["POST"])
    def api_sequence_start(seq_id: str) -> Any:
        """Start a sequence."""
        if not sequence_manager or not event_loop:
            return jsonify({"error": "Sequences not available"}), 503
        future = asyncio.run_coroutine_threadsafe(
            sequence_manager.start_sequence(seq_id), event_loop
        )
        try:
            result = future.result(timeout=5.0)
            if result:
                return jsonify({"status": "ok"})
            return jsonify({"error": "Failed to start"}), 400
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @app.route("/api/sequences/<seq_id>/stop", methods=["POST"])
    def api_sequence_stop(seq_id: str) -> Any:
        """Stop a sequence."""
        if not sequence_manager or not event_loop:
            return jsonify({"error": "Sequences not available"}), 503
        future = asyncio.run_coroutine_threadsafe(
            sequence_manager.stop_sequence(seq_id), event_loop
        )
        try:
            future.result(timeout=5.0)
            return jsonify({"status": "ok"})
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @app.route("/api/sequences/<seq_id>/pause", methods=["POST"])
    def api_sequence_pause(seq_id: str) -> Any:
        """Pause a sequence."""
        if not sequence_manager or not event_loop:
            return jsonify({"error": "Sequences not available"}), 503
        future = asyncio.run_coroutine_threadsafe(
            sequence_manager.pause_sequence(seq_id), event_loop
        )
        try:
            result = future.result(timeout=5.0)
            if result:
                return jsonify({"status": "ok"})
            return jsonify({"error": "Not running"}), 400
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @app.route("/api/sequences/<seq_id>/resume", methods=["POST"])
    def api_sequence_resume(seq_id: str) -> Any:
        """Resume a paused sequence."""
        if not sequence_manager or not event_loop:
            return jsonify({"error": "Sequences not available"}), 503
        future = asyncio.run_coroutine_threadsafe(
            sequence_manager.resume_sequence(seq_id), event_loop
        )
        try:
            result = future.result(timeout=5.0)
            if result:
                return jsonify({"status": "ok"})
            return jsonify({"error": "Not paused"}), 400
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    return app
