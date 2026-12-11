"""Input event manager: input events from sinks and from sources.

Sinks' INPUT_EVENTs arrive over the shared sink connection pool. Sources
are not in that pool (it holds claim sessions and keys, which are about
sinks), so for each online source this manager probes its capabilities and,
if it declares inputs, holds one connection of its own to it to hear its
INPUT_EVENTs. Input states and listeners are keyed by device id, whichever
kind of device it is; rules call it sink_id for historical reasons.
"""

import asyncio
import logging
from typing import Any, Callable

from libltp import Message, MessageType, capability_request
from libltp.transport import ControlClient

from ltp_controller.controller import Controller, DeviceState
from ltp_controller.rules import InputState

# Avoid circular import
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ltp_controller.sink_connection_pool import SinkConnectionPool

logger = logging.getLogger(__name__)

# How often to look for sources whose input connection has dropped (a source
# that restarts usually re-advertises first, which reconnects at once).
SOURCE_RETRY_S = 5.0

# Type for input event callbacks
# (sink_id, input_id, name, input_type, old_value, new_value)
InputEventCallback = Callable[[str, int, str, str, Any, Any], None]
# Type for input load callbacks: (device_id, input_id, value)
InputLoadCallback = Callable[[str, int, Any], None]

# Callback for a device's inputs starting or ceasing to be heard:
# (device_id, connected)
InputConnectionCallback = Callable[[str, bool], None]


class InputEventManager:
    """Manages input events received from sinks.

    Listens for INPUT_EVENT messages via the shared connection pool and
    tracks the current state of all inputs. Notifies listeners when input
    values change.
    """

    def __init__(
        self,
        controller: Controller,
        connection_pool: "SinkConnectionPool | None" = None,
    ):
        self.controller = controller
        self._pool = connection_pool
        self._input_states: dict[str, dict[int, InputState]] = {}  # sink_id -> {input_id -> state}
        self._listeners: list[InputEventCallback] = []
        self._load_listeners: list[InputLoadCallback] = []
        self._connection_listeners: list[InputConnectionCallback] = []
        self._heard: dict[str, bool] = {}  # is_connected() as connection listeners last heard it
        self._running = False
        self._retry_task: asyncio.Task | None = None
        # Sources: one held connection to each that declares inputs.
        self._source_clients: dict[str, ControlClient] = {}
        self._source_has_inputs: dict[str, bool] = {}  # what the last probe found
        self._source_connecting: set[str] = set()
        self._tasks: set[asyncio.Task] = set()
        controller.on_device_id_change(self._on_device_id_change)

    def _on_device_id_change(self, old_id: str, new_id: str) -> None:
        """Carry a device's known input states over to its new stable ID."""
        if old_id in self._input_states and new_id not in self._input_states:
            self._input_states[new_id] = self._input_states.pop(old_id)
        self._heard.pop(old_id, None)  # reported afresh under the new ID
        # A source's connection reports under the ID it was opened with:
        # drop it; the retry loop reconnects under the new one.
        self._source_has_inputs.pop(old_id, None)
        client = self._source_clients.pop(old_id, None)
        if client is not None:
            self._spawn(client.close())

    def _spawn(self, coro) -> None:
        """Run a background task, keeping a reference until it finishes."""
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def set_connection_pool(self, pool: "SinkConnectionPool") -> None:
        """Set the connection pool (for late binding)."""
        self._pool = pool

    def add_listener(self, callback: InputEventCallback) -> None:
        """Add a listener for input events.

        Args:
            callback: Function called with (sink_id, input_id, name, type, old_val, new_val)
        """
        if callback not in self._listeners:
            self._listeners.append(callback)

    def remove_listener(self, callback: InputEventCallback) -> None:
        """Remove a listener."""
        if callback in self._listeners:
            self._listeners.remove(callback)

    def add_load_listener(self, callback: InputLoadCallback) -> None:
        """Add a listener for input values read from a device.

        Called with (device_id, input_id, value) for every input in a
        capability reply: when a device's inputs are first loaded, and each
        time they are loaded again. This is not an input event: the value
        may be the one already known. It is how a level rule learns its
        input's current value without waiting for it to change.
        """
        if callback not in self._load_listeners:
            self._load_listeners.append(callback)

    def remove_load_listener(self, callback: InputLoadCallback) -> None:
        """Remove a load listener."""
        if callback in self._load_listeners:
            self._load_listeners.remove(callback)

    def add_connection_listener(self, callback: InputConnectionCallback) -> None:
        """Add a listener for a device's inputs starting or ceasing to be
        heard.

        Called with (device_id, connected) for a device whose inputs are
        known, once when they are first loaded and then at every change of
        is_connected(): the connection dropped or came back, or the
        controller marked the device offline. A drop is noticed at the next
        pass of the retry loop, so within SOURCE_RETRY_S. When a connection
        comes back, the values read on it are reported first (to the event
        and load listeners) and the connection after them.
        """
        if callback not in self._connection_listeners:
            self._connection_listeners.append(callback)

    def remove_connection_listener(self, callback: InputConnectionCallback) -> None:
        """Remove a connection listener."""
        if callback in self._connection_listeners:
            self._connection_listeners.remove(callback)

    def _check_connections(self) -> None:
        """Tell the connection listeners of every device with known inputs
        whose connection came or went since they were last told."""
        for device_id in list(self._input_states):
            connected = self.is_connected(device_id)
            if self._heard.get(device_id) is connected:
                continue
            self._heard[device_id] = connected
            logger.debug(f"Inputs of {device_id}: {'heard' if connected else 'not heard'}")
            for listener in list(self._connection_listeners):
                try:
                    listener(device_id, connected)
                except Exception as e:
                    logger.error(f"Input connection listener error: {e}")

    def get_inputs_for_device(self, device_id: str) -> list[InputState]:
        """Get all known inputs for a sink or a source."""
        return self.get_inputs_for_sink(device_id)

    def get_inputs_for_sink(self, sink_id: str) -> list[InputState]:
        """Get all known inputs for a device (sink or source) by its ID."""
        if sink_id in self._input_states:
            return list(self._input_states[sink_id].values())
        return []

    def get_all_inputs(self) -> dict[str, list[InputState]]:
        """Get all inputs grouped by sink ID."""
        return {
            sink_id: list(inputs.values())
            for sink_id, inputs in self._input_states.items()
        }

    def get_input_state(self, sink_id: str, input_id: int) -> InputState | None:
        """Get the current state of a specific input."""
        if sink_id in self._input_states:
            return self._input_states[sink_id].get(input_id)
        return None

    async def start(self) -> None:
        """Start the input event manager."""
        if self._running:
            return

        self._running = True
        logger.info("Input event manager starting...")

        # Register for sink and source discovery callbacks
        self.controller.on_sink_change(self._on_sink_change)
        self.controller.on_source_change(self._on_source_change)

        # Register as listener for unsolicited messages (INPUT_EVENT)
        if self._pool:
            self._pool.add_unsolicited_listener(self._handle_message)

        # Load initial inputs from all existing online sinks and sources
        for sink in self.controller.online_sinks:
            asyncio.create_task(self._load_inputs_for_sink(sink))
        for source in self.controller.online_sources:
            self._spawn(self._connect_source(source))

        # Start periodic retry loop for sinks missing inputs
        self._retry_task = asyncio.create_task(self._retry_load_inputs_loop())

        logger.info("Input event manager started")

    async def stop(self) -> None:
        """Stop the input event manager."""
        if not self._running:
            return

        self._running = False

        # Cancel retry task
        if self._retry_task:
            self._retry_task.cancel()
            try:
                await self._retry_task
            except asyncio.CancelledError:
                pass
            self._retry_task = None

        # Unregister from pool
        if self._pool:
            self._pool.remove_unsolicited_listener(self._handle_message)

        # Close source connections
        for task in list(self._tasks):
            task.cancel()
        for client in list(self._source_clients.values()):
            try:
                await client.close()
            except Exception:
                pass
        self._source_clients.clear()

        logger.info("Input event manager stopped")

    def _on_sink_change(self, sink: DeviceState, is_online: bool) -> None:
        """Handle sink discovery/removal events."""
        if is_online:
            # New sink or sink came online - load its inputs
            asyncio.create_task(self._load_inputs_for_sink(sink))
        else:
            self._check_connections()

    def _on_source_change(self, source: DeviceState, is_online: bool) -> None:
        """Source discovered, re-advertised or gone: (re)connect or drop."""
        if is_online:
            self._spawn(self._connect_source(source))
        else:
            client = self._source_clients.pop(source.id, None)
            if client is not None:
                self._spawn(client.close())
            self._check_connections()

    async def _connect_source(self, source: DeviceState) -> None:
        """Probe a source for inputs; hold a connection to it if it has any.

        The capability reply on that connection gives the inputs' current
        values. A value that differs from the one known before (the source
        restarted, or changed while the connection was down) is reported to
        listeners like an INPUT_EVENT, so rules do not miss it.
        """
        source_id = source.id
        if source_id in self._source_connecting:
            return
        self._source_connecting.add(source_id)
        client: ControlClient | None = None
        try:
            old = self._source_clients.get(source_id)
            if old is not None:
                if old.is_connected and (old.host, old.port) == (source.host, source.port):
                    return
                self._source_clients.pop(source_id, None)
                await old.close()

            client = ControlClient(
                source.host,
                source.port,
                handler=lambda msg, sid=source_id: self._handle_message(sid, msg),
                # Held open and mostly silent: notice a restarted source.
                keepalive=True,
            )
            await client.connect(timeout=5.0)
            resp = await client.request(capability_request(0), timeout=5.0)
            inputs = (resp.data.get("device") or {}).get("inputs") or []
            self._source_has_inputs[source_id] = bool(inputs)
            if not inputs:
                await client.close()
                client = None
                return
            if not self._running:
                return
            self._source_clients[source_id] = client
            client = None  # kept
            self._load_input_states(source_id, inputs, notify_changes=True)
            # After the values: a rule that went by "unreachable" must not
            # be handed the value from before the gap as the current one.
            self._check_connections()
            logger.info(f"Listening to {len(inputs)} inputs of source {source.name}")
        except Exception as e:
            logger.debug(f"Source {source.name}: no input connection ({type(e).__name__}: {e})")
        finally:
            self._source_connecting.discard(source_id)
            if client is not None:
                try:
                    await client.close()
                except Exception:
                    pass

    def is_connected(self, device_id: str) -> bool:
        """Whether inputs from this sink or source are being heard."""
        client = self._source_clients.get(device_id)
        if client is not None:
            return client.is_connected
        return self.is_connected_to_sink(device_id)

    async def _retry_load_inputs_loop(self) -> None:
        """Periodically retry loading inputs for sinks that don't have them
        yet, and reconnect to sources whose input connection dropped."""
        while self._running:
            await asyncio.sleep(SOURCE_RETRY_S)

            self._check_connections()

            for source in self.controller.online_sources:
                known = self._source_has_inputs.get(source.id)
                client = self._source_clients.get(source.id)
                if known is None or (known and (client is None or not client.is_connected)):
                    self._spawn(self._connect_source(source))

            for sink in self.controller.online_sinks:
                sink_id = sink.id
                # Check if this sink should have inputs but we don't have them
                has_inputs_in_caps = (
                    sink.capabilities and
                    sink.capabilities.get("inputs") and
                    len(sink.capabilities.get("inputs", [])) > 0
                )
                have_loaded_inputs = (
                    sink_id in self._input_states and
                    len(self._input_states[sink_id]) > 0
                )

                if has_inputs_in_caps and not have_loaded_inputs:
                    logger.debug(f"Retrying input load for sink {sink.name}")
                    await self._load_inputs_for_sink(sink)

    async def _load_inputs_for_sink(self, sink: DeviceState) -> None:
        """Load input states for a sink from cached capabilities or via query."""
        sink_id = sink.id
        inputs = []

        # Wait briefly for capabilities to be populated (they're fetched async on discovery)
        for _ in range(5):
            if sink.capabilities:
                break
            await asyncio.sleep(0.5)

        # First try to get inputs from the controller's cached capabilities
        if sink.capabilities:
            inputs = sink.capabilities.get("inputs", [])
            if inputs:
                logger.debug(f"Using {len(inputs)} cached inputs from controller for {sink_id}")

        # If no cached inputs and pool is available, query the sink
        if not inputs and self._pool:
            # Wait briefly for pool connection
            for _ in range(5):
                if self._pool.is_connected(sink_id):
                    break
                await asyncio.sleep(0.5)

            if self._pool.is_connected(sink_id):
                try:
                    cap_req = capability_request(0)
                    cap_resp = await self._pool.request(sink_id, cap_req, timeout=5.0)

                    if cap_resp and "device" in cap_resp.data:
                        device = cap_resp.data["device"]
                        inputs = device.get("inputs", [])
                        if inputs:
                            logger.debug(f"Queried {len(inputs)} inputs from sink {sink_id}")
                        else:
                            logger.debug(f"Sink {sink_id} has no inputs in capability response")

                except Exception as e:
                    logger.warning(f"Failed to query inputs from {sink_id}: {e}")

        if not inputs:
            return

        self._load_input_states(sink_id, inputs)
        self._check_connections()
        logger.info(f"Loaded {len(inputs)} initial inputs for sink {sink_id}")

    def _load_input_states(
        self, device_id: str, inputs: list[dict[str, Any]], notify_changes: bool = False
    ) -> None:
        """Set input states from a capability reply's "inputs" list."""
        states = self._input_states.setdefault(device_id, {})
        for inp in inputs:
            input_id = inp.get("id")
            if input_id is None:
                continue
            old = states.get(input_id)
            state = InputState(
                input_id=input_id,
                name=inp.get("name", f"Input {input_id}"),
                input_type=inp.get("type", "unknown"),
                value=inp.get("value"),
                timestamp=None,
            )
            states[input_id] = state
            if notify_changes and old is not None and old.value != state.value:
                self._notify(device_id, state, old.value)
            for listener in list(self._load_listeners):
                try:
                    listener(device_id, input_id, state.value)
                except Exception as e:
                    logger.error(f"Input load listener error: {e}")

    def _notify(self, device_id: str, state: InputState, old_value: Any) -> None:
        for listener in self._listeners:
            try:
                listener(
                    device_id, state.input_id, state.name, state.input_type, old_value, state.value
                )
            except Exception as e:
                logger.error(f"Input event listener error: {e}")

    def _handle_message(self, sink_id: str, message: Message) -> None:
        """Handle incoming messages from a sink (via pool)."""
        if message.type == MessageType.INPUT_EVENT:
            self._handle_input_event(sink_id, message)

    def _handle_input_event(self, sink_id: str, msg: Message) -> None:
        """Handle an input event message from a sink."""
        input_id = msg.data.get("input_id")
        input_name = msg.data.get("input_name", f"Input {input_id}")
        input_type = msg.data.get("input_type", "unknown")
        value = msg.data.get("value")
        timestamp = msg.data.get("timestamp")

        if input_id is None:
            logger.warning(f"INPUT_EVENT from {sink_id} missing input_id")
            return

        # Get old value
        old_value = None
        if sink_id in self._input_states and input_id in self._input_states[sink_id]:
            old_value = self._input_states[sink_id][input_id].value

        # Update state
        if sink_id not in self._input_states:
            self._input_states[sink_id] = {}

        self._input_states[sink_id][input_id] = InputState(
            input_id=input_id,
            name=input_name,
            input_type=input_type,
            value=value,
            timestamp=timestamp,
        )

        logger.debug(
            f"Input event: sink={sink_id} input={input_id} ({input_name}) "
            f"type={input_type} value={old_value} -> {value}"
        )

        # Notify listeners
        for listener in self._listeners:
            try:
                listener(sink_id, input_id, input_name, input_type, old_value, value)
            except Exception as e:
                logger.error(f"Input event listener error: {e}")

    def is_connected_to_sink(self, sink_id: str) -> bool:
        """Check if we have an active connection to a sink (via pool)."""
        if self._pool:
            return self._pool.is_connected(sink_id)
        return False
