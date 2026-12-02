"""Main interface to the duotecno bus."""

from __future__ import annotations
import asyncio
import contextlib
import json
import logging
import time
from typing import Any, Final
from collections import deque
from yarl import URL
from .exceptions import LoadFailure, InvalidPassword
from .protocol import (
    NodeType,
    Packet,
    EV_CLIENTCONNECTSET_3,
    EV_NODEDATABASEINFO_0,
    EV_NODEDATABASEINFO_1,
    EV_HEARTBEATSTATUS_1,
)
from .node import Node
from .unit import (
    AudioExtUnit,
    BaseUnit,
    ControlUnit,
    DimUnit,
    DuoswitchUnit,
    SensUnit,
    SwitchUnit,
    VirtualUnit,
)
import aiohttp


PW_TIMEOUT: Final = 5
CONNECT_TIMEOUT: Final = 10
JSON_TIMEOUT: Final = 10
LOAD_NODE_TIMEOUT: Final = 60
LOAD_UNIT_TIMEOUT: Final = 120
# Heartbeat like the old Duotecno software (and Studio's live bus): ping after
# 10 s without any received data, give the link up after 30 s of silence.
HB_BUSEMPTY: Final = 10
HB_TIMEOUT: Final = 20
HB_INITIAL_DELAY: Final = 10
# Pause between commands to the bus (switch, dim, ...). Status requests are
# sent without pause: Home's gateway answered all 1580 units in 1.7 s
# (read-only probe 2026-12-02), where a 0.2 s pace took over 5 minutes.
COMMAND_PACE: Final = 0.1
# After the status sweep, units that did not answer are shown anyway.
SWEEP_GRACE: Final = 5
# The gateway reads at most 20 frames per pass (firmware ipapp-2); status
# requests go out in batches of that size with a short gap between batches.
SWEEP_BATCH: Final = 20
SWEEP_BATCH_GAP: Final = 0.01
# Status requests are answered from the gateway's own unit database, never
# from the CAN bus. Right after a gateway reboot that database is not ready
# yet ([209,5] -> [64,5,state], 2 = ready; status requests then fail with
# [17,128]), so the sweep waits for it.
DB_READY_POLL: Final = 2
DB_READY_TIMEOUT: Final = 300
SWEEP_ROUNDS: Final = 3
# Error codes in [17,<code>,...] that mean "ask again later".
STATUS_RETRY_ERRORS: Final = {0x80, 0x83}
# Plug-and-play watchdog. A "browse for physical nodes" (0xB8) puts every
# module in PnP state 1: it re-announces its physical address (bus event 39,
# tunnelled to us as [122,1,node,..,39,4,type,H,M,L]) every ~2.4 s until a
# 0xBD with its own address clears it (node firmware, disassembled
# 2026-12-02). A browse cut off before its acknowledgements leaves modules
# announcing for ever (Home had 61 after 2026-11-30). A module still
# announcing after PNP_STUCK_AFTER seconds is not part of a running browse
# any more (those collect answers within seconds), so we acknowledge it:
# the 0xBD only clears that module's PnP state.
PNP_STUCK_AFTER: Final = 300
PNP_GAP: Final = 15  # silence this long = it stopped announcing
PNP_REACK_AFTER: Final = 600  # at most one acknowledgement per module per 10 min
# Reconnect backoff: first retry after RECONNECT_MIN_DELAY seconds, doubling up
# to RECONNECT_MAX_DELAY, and it never gives up until disconnect() is called.
# Master-task state ([213,6] -> [66,6,state], also pushed): Studio dt5001.
MASTER_STATES: Final = {
    0: "Online idle",
    1: "Plug and play busy",
    2: "Browse busy",
    3: "Update database busy",
}
# Longest wait for one reply to a request ([209,1/2], [209,5], login, ...).
WAIT_TIMEOUT: Final = 10
RECONNECT_MIN_DELAY: Final = 5
RECONNECT_MAX_DELAY: Final = 60


class PyDuotecno:
    """Class that will will do the bus management.

    - send packets
    - receive packets
    - open and close the connection
    """

    writer: asyncio.StreamWriter | None = None
    reader: asyncio.StreamReader | None = None
    readerTask: asyncio.Task[None] | None = None
    hbTask: asyncio.Task[None] | None = None
    workTask: asyncio.Task[None] | None = None
    writerTask: asyncio.Task[None] | None = None
    statusTask: asyncio.Task[None] | None = None
    reconnectTask: asyncio.Task[None] | None = None
    receiveQueue: asyncio.Queue[Packet]
    sendQueue: asyncio.Queue[str]
    connectionOK: asyncio.Event
    heartbeatReceived: asyncio.Event
    nextHeartbeat: float
    packetToWaitFor: str | None = None
    packetWaiter: asyncio.Future[str] | None = None
    packetLock: asyncio.Lock
    nodes: dict[int, Node]
    host: str
    port: int
    password: str
    numNodes: int = 0
    json: dict[str, Any] | None = None
    json_url: str

    def __init__(self) -> None:
        self.nodes = {}
        self._log = logging.getLogger("pyduotecno")
        self._closing = False
        self.connectionOK = asyncio.Event()
        self.heartbeatReceived = asyncio.Event()
        self.packetLock = asyncio.Lock()
        self.receiveQueue = asyncio.Queue()
        self.sendQueue = asyncio.Queue()
        self._connection_listeners: list = []
        # Auto-reconnect only after a first successful connect: a failure
        # during connect() goes back to the caller (Home Assistant retries).
        self._established = False
        # Prefix of every node/unit id. Defaults to "host:port"; a caller can
        # keep it fixed so ids survive a change of the gateway's address.
        self.installation_id: str | None = None
        # Bus health: gateway identity (nodeinfo.json), master-task state.
        self.gateway_info: dict[str, Any] | None = None
        self.master_state: int | None = None
        # Plug-and-play watchdog (see PNP_STUCK_AFTER); can be switched off.
        self.pnp_watchdog = True
        self._pnp: dict[int, dict] = {}

    def on_connection_change(self, callback) -> None:
        """Register callback(connected: bool), called when the link goes down
        or comes back (after login and the database check)."""
        self._connection_listeners.append(callback)

    def remove_connection_change(self, callback) -> None:
        try:
            self._connection_listeners.remove(callback)
        except ValueError:
            pass

    def _notify_connection(self, connected: bool) -> None:
        for callback in list(self._connection_listeners):
            try:
                callback(connected)
            except Exception:  # noqa: BLE001
                self._log.exception("Connection listener failed")

    @property
    def connected(self) -> bool:
        """True while a logged-in connection to the gateway is up."""
        return self.connectionOK.is_set() and self.writer is not None

    def get_json(self) -> None | dict[str, Any]:
        if self.json is None:
            return None
        return self.json

    def get_units(self, unit_type: list[str] | str) -> list[BaseUnit]:
        res = []
        for node in self.nodes.values():
            for unit in node.get_unit_by_type(unit_type):
                res.append(unit)
        return res

    async def enableAllUnits(self) -> None:
        self._log.debug("Enable all Units on all nodes")
        for node in self.nodes.values():
            await node.enable()

    async def disableAllUnits(self) -> None:
        self._log.debug("Disable all Units on all nodes")
        for node in self.nodes.values():
            await node.disable()

    async def disconnect(self) -> None:
        """Close the connection for good: no automatic reconnect after this."""
        self._log.debug("Disconnecting")
        self._closing = True
        task = self.reconnectTask
        self.reconnectTask = None
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            await asyncio.wait([task])
        await self._teardown()
        self._log.debug("Disconnecting Finished")

    async def _teardown(self) -> None:
        """Stop the I/O tasks and close the socket, without giving up.

        Safe to call from one of the I/O tasks itself: the current task is
        never cancelled or awaited (awaiting yourself raises RuntimeError,
        which is what used to kill the old reconnect logic).
        """
        self.connectionOK.clear()
        current = asyncio.current_task()
        pending: list[asyncio.Task[None]] = []
        for task_name in ("readerTask", "hbTask", "workTask", "writerTask", "statusTask"):
            task = getattr(self, task_name, None)
            setattr(self, task_name, None)
            if task is None or task is current or task.done():
                continue
            task.cancel()
            pending.append(task)
        if pending:
            await asyncio.wait(pending)
        waiter = self.packetWaiter
        if waiter is not None and not waiter.done():
            waiter.set_exception(ConnectionError("Connection to gateway closed"))
            waiter.exception()  # mark retrieved: the waiting task may be gone
        writer = self.writer
        self.writer = None
        self.reader = None
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), timeout=5)

    async def connect(
        self, host: str, port: int, password: str, testOnly: bool = False, skipLoad: bool = False
    ) -> None:
        """Initialize the connection."""
        self.host = host
        self.port = port
        self.password = password
        self._closing = False
        self._established = False
        self.json_url = self._build_json_url(host)
        await self._do_connect(testOnly=testOnly, skipLoad=skipLoad)
        if not testOnly:
            self._established = True

    def _build_json_url(self, host: str) -> str:
        return str(
            URL.build(scheme="http", host=host, port=8080).with_path(
                "/fs/download/config/nodedatabase.json"
            )
        )

    def _supervise(self, task: asyncio.Task, name: str) -> asyncio.Task:
        """A task that dies with an unexpected error must not leave a client
        that looks connected but never updates: log it and reconnect."""

        def done(t: asyncio.Task) -> None:
            if t.cancelled():
                return
            err = t.exception()
            if err is None:
                return
            self._log.error("Duotecno %s task crashed: %r", name, err, exc_info=err)
            if name != "status":
                self._connection_lost(f"{name} task crashed")

        task.add_done_callback(done)
        return task

    def _connection_lost(self, reason: str) -> None:
        """Called by any I/O task that notices the link is gone.

        Never awaits the teardown itself: it hands the work to one separate
        reconnect task so the calling task can simply return.
        """
        if self._closing:
            return
        self.connectionOK.clear()
        if not self._established:
            # Still inside connect(): it fails and its caller decides.
            return
        if self.reconnectTask is not None and not self.reconnectTask.done():
            return
        self._notify_connection(False)
        self._log.warning(
            "Connection to Duotecno gateway %s:%s lost (%s); reconnecting",
            self.host,
            self.port,
            reason,
        )
        self.reconnectTask = asyncio.create_task(self._reconnect_loop())

    async def _reconnect_loop(self) -> None:
        """Reconnect until it works or disconnect() is called. Never gives up."""
        await self._teardown()
        await self.disableAllUnits()
        delay = RECONNECT_MIN_DELAY
        attempt = 0
        while not self._closing:
            await asyncio.sleep(delay)
            attempt += 1
            try:
                await self._do_connect(skipLoad=True)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - keep retrying on anything
                self._log.info(
                    "Reconnect attempt %d to %s:%s failed (%s: %s); next try in %ss",
                    attempt,
                    self.host,
                    self.port,
                    type(err).__name__,
                    err,
                    min(delay * 2, RECONNECT_MAX_DELAY),
                )
                await self._teardown()
                delay = min(delay * 2, RECONNECT_MAX_DELAY)
                continue
            if not self.connectionOK.is_set():
                # Dropped again between login and here; go round once more.
                await self._teardown()
                continue
            self._log.info(
                "Reconnected to Duotecno gateway %s:%s after %d attempt(s)",
                self.host,
                self.port,
                attempt,
            )
            return

    async def _do_connect(self, testOnly: bool = False, skipLoad: bool = False) -> None:
        # On a reconnect (skipLoad) the node/unit objects are kept: Home
        # Assistant entities hold references to them, so replacing them would
        # leave every entity listening to objects that never update again.
        reuse_nodes = skipLoad and bool(self.nodes)
        if not skipLoad:
            self.nodes = {}
        self._log.debug("Try to connect to %s:%s", self.host, self.port)
        self.reader, self.writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port),
            timeout=CONNECT_TIMEOUT,
        )
        self._log.debug("Connection established")
        self.packetWaiter = None
        self.packetToWaitFor = None
        self.packetLock = asyncio.Lock()
        self.heartbeatReceived.clear()
        self.nextHeartbeat = time.monotonic() + HB_BUSEMPTY
        self.receiveQueue = asyncio.Queue()
        self.sendQueue = asyncio.Queue()
        self.connectionOK.set()
        self.readerTask = self._supervise(asyncio.create_task(self._readTask()), "reader")
        self.writerTask = self._supervise(asyncio.create_task(self._writeTask()), "writer")
        self.workTask = self._supervise(asyncio.create_task(self._handleTask()), "handler")
        try:
            passw = [str(ord(i)) for i in self.password]
            try:
                answer = await self.waitForPacket(
                    "67,3",
                    f"[214,3,{len(passw)},{','.join(passw)}]",
                    timeout=PW_TIMEOUT,
                )
            except TimeoutError as e:
                # No answer at all: the gateway is busy or not a Duotecno
                # gateway, not a wrong password (that is answered [67,3,0]).
                raise TimeoutError("No login answer from the gateway") from e
            if str(answer).split(",")[2:3] != ["1"]:
                raise InvalidPassword("The gateway refused the password")

            if testOnly:
                await self.disconnect()
                return

            await self._wait_database_ready()

            if not reuse_nodes:
                self._log.info("Starting scan, json_url: %s", self.json_url)
                try:
                    await self.scanWithJSON(url=self.json_url, skipLoad=skipLoad, testOnly=testOnly)
                except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                    self._log.error(f"Error fetching JSON, Using bus scan client error: {e}")
                    self.json = None
                    self.nodes = {}
                    await self.scanWithBus(skipLoad=skipLoad, testOnly=testOnly)
                except (ValueError, TypeError, KeyError) as e:
                    self._log.error(f"Error parsing JSON scan data, Using bus scan: {e}")
                    self.json = None
                    self.nodes = {}
                    await self.scanWithBus(skipLoad=skipLoad, testOnly=testOnly)
        except BaseException:
            await self._teardown()
            raise

        if not self.connectionOK.is_set():
            raise ConnectionError("Connection lost during connect")
        self._log.info("Requesting unit status")
        self._notify_connection(True)
        self.statusTask = self._supervise(asyncio.create_task(self.requestStatus()), "status")
        self.hbTask = self._supervise(asyncio.create_task(self.heartbeatTask()), "heartbeat")

    async def fetch_json(self, url):
        timeout = aiohttp.ClientTimeout(total=JSON_TIMEOUT)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as response:
                response.raise_for_status()  # Raises if HTTP error
                # Gateway files may start with a UTF-8 byte-order mark
                # (config/audio.json does), which json.loads rejects.
                return json.loads((await response.read()).decode("utf-8-sig"))

    def _map_json_node_type(self, node_type: str | int | NodeType) -> NodeType:
        if isinstance(node_type, NodeType):
            return node_type
        if isinstance(node_type, int):
            return NodeType(node_type)

        node_type_map = {
            "Std. Node": NodeType.Standard,
            "Standard": NodeType.Standard,
            "Gateway": NodeType.Gateway,
            "Modem": NodeType.Modem,
            "Gui": NodeType.Gui,
        }
        return node_type_map.get(node_type, NodeType.UNKNOWN)

    def _map_json_unit_type(self, unit_type: str) -> type[BaseUnit]:
        unit_type_map: dict[str, type[BaseUnit]] = {
            "Relais": SwitchUnit,
            "Switch": SwitchUnit,
            "Sens": SensUnit,
            "Sensor": SensUnit,
            "Dimmer": DimUnit,
            "Motor": DuoswitchUnit,
            "Duoswitch": DuoswitchUnit,
            "Virtual": VirtualUnit,
            "Control": ControlUnit,
            "Audio": AudioExtUnit,
        }
        unit_class = unit_type_map.get(unit_type)
        if unit_class is None:
            # Audio, TX, AV matrix ...: no Home Assistant entity. Say so once
            # per type, not once per unit.
            logged = self.__dict__.setdefault("_logged_unit_types", set())
            if unit_type not in logged:
                logged.add(unit_type)
                self._log.info("Unit type %r is not supported; its units are skipped", unit_type)
            return BaseUnit
        return unit_class

    def _extract_json_devices(self, data: Any) -> list[dict[str, Any]]:
        if isinstance(data, dict):
            if isinstance(data.get("devices"), list):
                return data["devices"]
            if isinstance(data.get("nodes"), list):
                return data["nodes"]
            if "nodedatabase" in data:
                return self._extract_json_devices(data["nodedatabase"])
            for value in data.values():
                if isinstance(value, (dict, list)):
                    try:
                        return self._extract_json_devices(value)
                    except KeyError:
                        continue
        elif isinstance(data, list):
            if all(isinstance(item, dict) for item in data):
                return data
        raise KeyError("devices")

    def _json_device_value(self, device: dict[str, Any], *keys: str, default: Any = None) -> Any:
        for key in keys:
            if key in device:
                return device[key]
        return default

    def _json_unit_value(self, unit: dict[str, Any], *keys: str, default: Any = None) -> Any:
        for key in keys:
            if key in unit:
                return unit[key]
        return default

    def _parse_json_int(self, value: Any, default: int = 0) -> int:
        if value is None:
            return default
        if isinstance(value, int):
            return value
        return int(str(value), 0)

    async def scanWithJSON(self, url: str, skipLoad: bool = False, testOnly: bool = False ) -> Any | None:
        self._log.info(f"Scanning with JSON: skipLoad: {skipLoad}, testOnly: {testOnly}")

        data = await self.fetch_json(url)
        # Different controller/legacy exports use slightly different top-level
        # shapes. Normalize them into the internal {"devices": [...]} format so
        # the rest of the integration can stay backend-agnostic.
        devices = self._extract_json_devices(data)
        normalized_devices: list[dict[str, Any]] = []
        for idx, device in enumerate(devices):
            if device.get("disabled"):
                # Disabled in the configuration: not on the bus, never answers.
                continue
            units = self._json_device_value(device, "units", "device_units", default=[])
            node_type = self._map_json_node_type(
                self._json_device_value(
                    device, "type", "node_type", "nodeTypeName", default=NodeType.UNKNOWN
                )
            )
            address = self._parse_json_int(
                self._json_device_value(
                    device, "log_address", "address", "nodeAddress", default=0
                )
            )
            node_name = self._json_device_value(
                device, "name", "node_name", default=f"Node {address}"
            )
            physical_address = str(
                self._json_device_value(device, "physicalAddress", default="")
            ).strip() or None
            software_version = str(
                self._json_device_value(device, "softwareVersion", default="")
            ).strip() or None
            normalized_device = {
                "name": node_name,
                "log_address": hex(address),
                "physical_address": physical_address,
                "software_version": software_version,
                "nr_units": int(
                    self._json_device_value(
                        device,
                        "nr_units",
                        "num_units",
                        "numberOfUnits",
                        default=len(units),
                    )
                ),
                "type": self._json_device_value(
                    device, "type", "node_type", "nodeTypeName", default="Unknown"
                ),
                "units": [],
            }

            self.nodes[address] = Node(
                name=node_name,
                installation_id=self.installation_id or f"{self.host}:{self.port}",
                address=address,
                index=idx,
                nodeType=node_type,
                numUnits=normalized_device["nr_units"],
                physicalAddress=physical_address,
                softwareVersion=software_version,
                writer=self.write,
                pwaiter=self.waitForPacket,
                connected=lambda: self.connected,
            )

            for idx2, unit in enumerate(units):
                # Keep the raw Duotecno name for stable entity naming. The JSON
                # friendlyName is preserved separately as metadata.
                unit_name = str(
                    self._json_unit_value(unit, "unit_name", "name", default="")
                )
                friendly_name = str(
                    self._json_unit_value(unit, "friendlyName", default="")
                ).strip()
                # The mobile apps hide units both via visibleInApps and via a
                # leading comma convention; mirror that filtering in HA.
                if not self._json_unit_value(unit, "visibleInApps", default=True):
                    continue
                if unit_name.startswith(","):
                    continue
                
                unit_type = str(
                    self._json_unit_value(
                        unit, "unit_type", "type", "unitTypeName", default=""
                    )
                )
                self._log.debug(f"Unit: {unit_type}")
                u = self._map_json_unit_type(unit_type)
                unit_address = self._parse_json_int(
                    self._json_unit_value(
                        unit, "unit_address", "address", "unit", "unitAddress", default=0
                    )
                )
                device_class = str(
                    self._json_unit_value(unit, "device_class", "deviceClass", default="")
                )
                new_unit = u(
                    self.nodes[address],
                    name=unit_name,
                    friendly_name=friendly_name or None,
                    unit=unit_address,
                    device_class=device_class,
                    writer=self.nodes[address].writer,
                )
                if isinstance(new_unit, SensUnit):
                    config = self._json_unit_value(unit, "unitConfig", "unit_config", default="")
                    try:
                        new_unit.sensor_type = self._parse_json_int(
                            f"0x{config}" if isinstance(config, str) and config and not config.startswith("0x") else config
                        ) & 3
                    except ValueError:
                        pass
                if unit_address in self.nodes[address].units:
                    self._log.warning(
                        "nodedatabase.json lists unit %#04x of node %#04x twice; the last one is used",
                        unit_address,
                        address,
                    )
                if isinstance(new_unit, VirtualUnit):
                    new_unit.is_mood = bool(self._json_unit_value(unit, "isMood", default=False))
                    new_unit.user_adjustable = bool(
                        self._json_unit_value(unit, "userAdjustable", default=False)
                    )
                self.nodes[address].units[unit_address] = new_unit
                normalized_device["units"].append(
                    {
                        "unit_name": unit_name,
                        "friendly_name": friendly_name,
                        "unit_address": hex(unit_address),
                        "unit_type": unit_type,
                        "device_class": device_class,
                        "area": str(self._json_unit_value(unit, "area", default="")),
                        "floor": str(self._json_unit_value(unit, "floor", default="")),
                        "building": str(self._json_unit_value(unit, "building", default="")),
                        "visible_in_apps": True,
                        "is_mood": bool(self._json_unit_value(unit, "isMood", default=False)),
                    }
                )
            self.nodes[address].isLoaded.set()
            normalized_devices.append(normalized_device)

        # Store the normalized export for the HA wrapper, which uses it for
        # area/floor assignment after entities are created.
        self.json = {"devices": normalized_devices}
        self.json_node_count = len(devices)
        await self._load_gateway_info()
        await self._load_audio_names()
        await self._load_moods()
        await self._load_dali_groups()

    async def _wait_database_ready(self) -> None:
        """Wait until the gateway's unit database is ready ([64,5,2]).

        A gateway that does not answer [209,5] (older firmware) is assumed
        ready. Raises LoadFailure when it stays not ready too long; the caller
        (setup or the reconnect loop) retries later.
        """
        deadline = time.monotonic() + DB_READY_TIMEOUT
        while True:
            try:
                frame = await self.waitForPacket("64,5", "[209,5]", timeout=PW_TIMEOUT)
            except TimeoutError:
                if not self.connectionOK.is_set():
                    raise ConnectionError("Connection lost while waiting for the database")
                self._log.debug("No database state reply; assuming ready")
                return
            try:
                state = int(str(frame).split(",")[2])
            except (IndexError, ValueError):
                return
            if state == 2:
                return
            if time.monotonic() > deadline:
                raise LoadFailure(f"Gateway database not ready (state {state})")
            self._log.info(
                "Gateway database not ready yet (state %s, e.g. just rebooted); waiting",
                state,
            )
            await asyncio.sleep(DB_READY_POLL)

    async def _load_gateway_info(self) -> None:
        """Gateway identity and firmware from http://<host>:8080/nodeinfo.json."""
        url = str(URL.build(scheme="http", host=self.host, port=8080).with_path("/nodeinfo.json"))
        try:
            info = await self.fetch_json(url)
        except Exception as err:  # noqa: BLE001 - optional metadata
            self._log.info("No gateway info from %s (%s)", url, err)
            return
        if isinstance(info, dict):
            self.gateway_info = info
            try:
                gateway = self.nodes.get(int(str(info.get("logicalAddress", "0xfc")), 0))
            except ValueError:
                gateway = None
            if gateway is not None:
                gateway.softwareVersion = info.get("softwareVersion") or gateway.softwareVersion
                gateway.productName = info.get("productName")

    def _http_url(self, path: str) -> str:
        return str(URL.build(scheme="http", host=self.host, port=8080).with_path(path))

    async def fetch_schedules(self) -> list[dict[str, Any]] | None:
        """The gateway's schedules (config/scheduling.json), read only."""
        try:
            data = await self.fetch_json(self._http_url("/config/download/scheduling.json"))
        except Exception as err:  # noqa: BLE001
            self._log.info("No schedules from the gateway (%s)", err)
            return None
        items = data.get("items") if isinstance(data, dict) else None
        return items if isinstance(items, list) else None

    async def fetch_schedule_tag(self) -> str | None:
        """Change stamp of the schedules (/schedulecfg/tag): re-read on change."""
        try:
            data = await self.fetch_json(self._http_url("/schedulecfg/tag"))
        except Exception:  # noqa: BLE001
            return None
        return str(data.get("tag")) if isinstance(data, dict) and data.get("tag") else None

    async def fetch_firmware_feed(self, url: str | None = None) -> dict[str, Any] | None:
        """Duotecno's public firmware feed (read only)."""
        from .extras import FIRMWARE_FEED_URL

        try:
            data = await self.fetch_json(url or FIRMWARE_FEED_URL)
        except Exception as err:  # noqa: BLE001
            self._log.info("Firmware feed not reachable (%s)", err)
            return None
        return data if isinstance(data, dict) else None

    async def request_master_state(self) -> int | None:
        """Ask the gateway for its master-task state ([213,6], read only)."""
        try:
            frame = await self.waitForPacket("66,6", "[213,6]", timeout=PW_TIMEOUT)
            self.master_state = int(str(frame).split(",")[2])
        except (TimeoutError, ConnectionError, IndexError, ValueError):
            pass
        return self.master_state

    async def get_database_node_count(self) -> int | None:
        """How many nodes the gateway's own database holds ([209,0] ->
        [64,0,n]). The gateway never updates nodedatabase.json itself, so a
        higher count means nodes are missing from that export."""
        try:
            frame = await self.waitForPacket("64,0", "[209,0]", timeout=PW_TIMEOUT)
            return int(str(frame).split(",")[2])
        except (TimeoutError, ConnectionError, IndexError, ValueError):
            return None

    async def _load_dali_groups(self) -> None:
        """DALI group membership per DALI Dim Master module, from the
        gateway's config/daligroups.json (written by Duotecno Studio).

        A 0x62 module maps unit n (0-63) to lamp short address n and unit
        0x40+g to group g; which lamps are in a group is stored only in the
        lamps and cannot be read through the module, hence the file:
        {"version": 1, "modules": [{"node": "0x04", "lamps": {"0": [0, 3]}}]}
        """
        try:
            data = await self.fetch_json(self._http_url("/fs/download/config/daligroups.json"))
        except Exception:  # noqa: BLE001 - optional file
            return
        for module in (data.get("modules") if isinstance(data, dict) else None) or []:
            try:
                node = self.nodes.get(self._parse_json_int(module.get("node")))
            except (TypeError, ValueError):
                continue
            if node is None:
                continue
            for number, unit in node.units.items():
                if isinstance(unit, DimUnit):
                    unit.dali_members, unit.dali_in_groups = [], []
                    unit.dali_address = number if number < 0x40 else None
                    unit.dali_group = number - 0x40 if 0x40 <= number < 0x50 else None
            for address, groups in (module.get("lamps") or {}).items():
                try:
                    lamp = node.units.get(int(address))
                except ValueError:
                    continue
                if not isinstance(lamp, DimUnit):
                    continue
                for g in groups or []:
                    group = node.units.get(0x40 + int(g)) if 0 <= int(g) < 16 else None
                    if isinstance(group, DimUnit) and group not in lamp.dali_in_groups:
                        lamp.dali_in_groups.append(group)
                        group.dali_members.append(lamp)
            self._log.info(
                "DALI groups for node %s: %d lamps in groups",
                node.name,
                sum(1 for u in node.units.values() if getattr(u, "dali_in_groups", None)),
            )

    async def _load_moods(self) -> None:
        """The gateway's config/moods.json (what the Duotecno apps use) marks
        the gateway's virtuals that users may switch ("userAdjustable", e.g.
        "After 22h"). Entry ids are unit numbers on the gateway node."""
        gateway = next(
            (n for n in self.nodes.values() if n.nodeType == NodeType.Gateway),
            self.nodes.get(0xFC),
        )
        if gateway is None:
            return
        url = str(
            URL.build(scheme="http", host=self.host, port=8080).with_path(
                "/config/download/moods.json"
            )
        )
        try:
            data = await self.fetch_json(url)
        except Exception as err:  # noqa: BLE001 - optional metadata
            self._log.info("No moods from %s (%s)", url, err)
            return
        entries = data.get("moods") if isinstance(data, dict) else None
        for entry in entries or []:
            try:
                unit = gateway.units.get(int(entry["id"]))
            except (KeyError, TypeError, ValueError):
                continue
            if isinstance(unit, VirtualUnit) and entry.get("userAdjustable"):
                unit.user_adjustable = True

    async def _load_audio_names(self) -> None:
        """Destination and source names for audio units from the gateway's
        config/audio.json (what the Duotecno apps use). Optional."""
        audio_units = [u for u in self.get_units("AudioExtUnit")]
        if not audio_units:
            return
        url = str(
            URL.build(scheme="http", host=self.host, port=8080).with_path(
                "/fs/download/config/audio.json"
            )
        )
        try:
            rooms = await self.fetch_json(url)
        except Exception as err:  # noqa: BLE001 - names are a nice-to-have
            self._log.info("No audio names from %s (%s)", url, err)
            return
        if not isinstance(rooms, list):
            return
        for room in rooms:
            try:
                node = int(room["nodeaddress"]) & 0xFF
                unit = self.nodes.get(node, None) and self.nodes[node].units.get(
                    int(room["unitaddress"])
                )
            except (KeyError, TypeError, ValueError):
                continue
            if not isinstance(unit, AudioExtUnit):
                continue
            destinations = []
            for slot, dest in enumerate(room.get("destinations") or []):
                if slot > 3:
                    break
                destinations.append(
                    {
                        "slot": slot,
                        "name": str(dest.get("name") or f"{unit.name} {slot + 1}"),
                        "max_volume": int(dest.get("maxvolume") or 100),
                    }
                )
                for src in dest.get("sources") or []:
                    try:
                        unit.source_names[int(src["sourcenr"])] = str(src["name"])
                    except (KeyError, TypeError, ValueError):
                        continue
            unit.destinations = destinations

    async def requestStatus(self) -> None:
        """Ask every unit for its status. Each unit turns available as soon as
        its own answer arrives; the rest after SWEEP_GRACE seconds. If the
        gateway answered "not ready / status unavailable" to any request, the
        sweep is repeated once its database is ready (up to SWEEP_ROUNDS)."""
        started = time.monotonic()
        count = 0
        try:
            for round_nr in range(1, SWEEP_ROUNDS + 1):
                self._status_errors = 0
                for node in list(self.nodes.values()):
                    for unit in node.get_units():
                        await unit.requestStatus()
                        count += 1
                await asyncio.sleep(SWEEP_GRACE)
                if not self._status_errors:
                    break
                self._log.info(
                    "Gateway answered %d status requests with 'not ready'; "
                    "sweep round %d of %d",
                    self._status_errors,
                    round_nr + 1,
                    SWEEP_ROUNDS,
                )
                await self._wait_database_ready()
        except (ConnectionError, LoadFailure):
            # The link dropped mid-way; the reconnect loop will run this again.
            return
        except Exception:  # noqa: BLE001
            self._log.exception("Status sweep failed; showing units anyway")
        self._log.info(
            "Status sweep (%d requests) done in %.1fs", count, time.monotonic() - started
        )
        await self.enableAllUnits()

    async def _request_nodes(self, count: int) -> None:
        for i in range(count):
            try:
                await self.waitForPacket(f"64,1,{i}", f"[209,1,{i}]")
            except (TimeoutError, ConnectionError):
                self._log.warning("No answer for node %d of %d during the bus scan", i + 1, count)

    async def scanWithBus(self, skipLoad: bool = False, testOnly: bool = False) -> None:
        if testOnly:
            return
        # do we need to reload the modules?
        if not skipLoad:
            self._bus_scanning = True
            await self.write("[209,5]")
            await self.write("[209,0]")
            try:
                await asyncio.wait_for(self._loadTaskNodes(), timeout=LOAD_NODE_TIMEOUT)
                self._log.info("Nodes discoverd")

                async def load_units() -> None:
                    for n in list(self.nodes.values()):
                        await n.load()
                        await asyncio.sleep(0.1)
                    await self._loadTaskUnits()

                await asyncio.wait_for(load_units(), timeout=LOAD_UNIT_TIMEOUT)
                self._log.info("Units discoverd")
            except TimeoutError as e:
                raise LoadFailure(
                    "Timed out scanning nodes/units from bus"
                ) from e
            finally:
                self._bus_scanning = False

    async def write(self, msg: str) -> None:
        """Queue a message for the gateway.

        Raises ConnectionError (an OSError) while the gateway is unreachable,
        so a Home Assistant service call fails visibly instead of silently.
        """
        writer = self.writer
        if writer is None or not self.connectionOK.is_set():
            raise ConnectionError(
                f"Not connected to Duotecno gateway {getattr(self, 'host', '?')}:"
                f"{getattr(self, 'port', '?')} (reconnecting)"
            )
        if writer.transport.is_closing():
            self._connection_lost("socket closing")
            raise ConnectionError("Connection to Duotecno gateway is closing")
        self._log.debug("TX: %s", msg)
        await self.sendQueue.put(msg)

    async def _writeTask(self) -> None:
        status_batch = 0
        while True:
            msg = await self.sendQueue.get()
            writer = self.writer
            if writer is None:
                return
            try:
                writer.write(f"{msg}{chr(10)}".encode())
                await writer.drain()
            except (OSError, RuntimeError) as err:
                self._connection_lost(f"write failed: {err!r}")
                return
            if not msg.startswith("[209,3,"):
                await asyncio.sleep(COMMAND_PACE)
                status_batch = 0
            else:
                status_batch += 1
                if status_batch >= SWEEP_BATCH:
                    status_batch = 0
                    await asyncio.sleep(SWEEP_BATCH_GAP)

    async def _loadTaskNodes(self) -> None:
        while len(self.nodes) < 1:
            await asyncio.sleep(3)
        while True:
            if len(self.nodes) == self.numNodes:
                return
            await asyncio.sleep(1)

    async def _loadTaskUnits(self) -> None:
        while True:
            c = 0
            for n in self.nodes.values():
                if n.isLoaded.is_set():
                    c += 1
                if c == len(self.nodes):
                    return
            await asyncio.sleep(1)

    def _raw_bus_frame(self, frame: str) -> None:
        """[122,1,node,unit,..,code,len,data]: note the sender as seen, and
        pass button events (codes 1/2/3) on to the unit."""
        parts = frame.split(",", 9)
        if len(parts) < 9 or parts[1] != "1":
            return
        try:
            node = self.nodes.get(int(parts[2]))
        except ValueError:
            return
        if node is None:
            return
        node.last_seen = time.time()
        if parts[7] in ("1", "2", "3"):
            try:
                f = [int(x) for x in frame.split(",")]
                unit = node.units.get(f[3])
            except ValueError:
                return
            handler = getattr(unit, "bus_event", None)
            if handler is not None:
                handler(f[7], f[9:9 + f[8]])

    def _pnp_announcement(self, frame: str) -> None:
        """Track [122,1,node,x,y,seq,hdr,39,len,type,H,M,L] announcements and
        acknowledge a module that has kept announcing for PNP_STUCK_AFTER s."""
        try:
            f = [int(x) for x in frame.split(",")]
        except ValueError:
            return
        if len(f) < 13 or f[1] != 1 or f[7] != 39 or f[8] < 4:
            return
        phys = (f[10] << 16) | (f[11] << 8) | f[12]
        if not 0 < phys < 0xFFFFFF:
            return
        now = time.monotonic()
        entry = self._pnp.get(phys)
        if entry is None or now - entry["last"] > PNP_GAP:
            entry = {"first": now, "last": now, "count": 0, "acked": entry["acked"] if entry else 0.0}
            self._pnp[phys] = entry
        entry["last"] = now
        entry["count"] += 1
        if (
            now - entry["first"] >= PNP_STUCK_AFTER
            and entry["count"] >= 10
            and now - entry["acked"] >= PNP_REACK_AFTER
        ):
            entry["acked"] = now
            self._log.warning(
                "Module %#04x (physical %06x) has been announcing itself for %d s "
                "(left in plug-and-play by an interrupted browse); acknowledging it",
                f[2],
                phys,
                int(now - entry["first"]),
            )
            ack = f"[245,1,0,255,255,255,96,189,3,{phys >> 16},{(phys >> 8) & 255},{phys & 255}]"
            task = asyncio.get_running_loop().create_task(self._send_quietly(ack))
            self._pnp_tasks = getattr(self, "_pnp_tasks", set())
            self._pnp_tasks.add(task)
            task.add_done_callback(self._pnp_tasks.discard)

    async def _send_quietly(self, msg: str) -> None:
        try:
            await self.write(msg)
        except ConnectionError:
            pass

    async def heartbeatTask(self) -> None:
        await asyncio.sleep(HB_INITIAL_DELAY)
        self._log.info("Starting HB task")
        while True:
            # Only ping when the bus has been silent for HB_BUSEMPTY seconds.
            while self.nextHeartbeat > time.monotonic():
                await asyncio.sleep(min(5, max(0.1, self.nextHeartbeat - time.monotonic())))
            self.heartbeatReceived.clear()
            try:
                self._log.debug("Sending heartbeat message")
                await self.write("[215,1]")
                await asyncio.wait_for(
                    self.heartbeatReceived.wait(), timeout=HB_TIMEOUT
                )
                self._log.debug("Received heartbeat message")
            except (TimeoutError, OSError):
                self._connection_lost("no heartbeat reply")
                return
            self.nextHeartbeat = time.monotonic() + HB_BUSEMPTY

    async def _readTask(self) -> None:
        """Reader task."""
        while True:
            reader = self.reader
            if reader is None:
                return
            try:
                tmp2 = await reader.readline()
            except ValueError:
                # Line longer than the stream limit; the buffer was dropped.
                self._log.warning("Discarded an over-long line from the gateway")
                continue
            except (OSError, asyncio.IncompleteReadError) as err:
                self._connection_lost(f"read failed: {err!r}")
                return
            if tmp2 == b"":
                # EOF: the gateway closed the socket (restart, reboot, ...).
                self._connection_lost("connection closed by gateway")
                return
            tmp = tmp2.decode(errors="replace").rstrip().replace("\x00", "")
            if tmp.startswith("[") and tmp.endswith("]"):
                tmp = tmp[1:-1]
            elif tmp.startswith("["):
                tmp = tmp[1:]
            if tmp == "":
                # Empty line: ignore it (this used to stop the reader for good).
                continue
            if tmp.startswith("122,"):
                # Raw CAN/DALI frames tunnelled by the gateway: only the PnP
                # announcements matter (watchdog), skip everything else.
                self.nextHeartbeat = time.monotonic() + HB_BUSEMPTY
                if self.pnp_watchdog and ",39," in tmp:
                    self._pnp_announcement(tmp)
                self._raw_bus_frame(tmp)
                continue
            self._log.debug('RX: "%s"', tmp)
            self.nextHeartbeat = time.monotonic() + HB_BUSEMPTY
            if tmp == "72,1" or tmp.startswith("72,1,"):
                # Heartbeat reply: signal it straight away so a busy receive
                # queue can never make it look late.
                self.heartbeatReceived.set()
            if await self._comparePacket(tmp):
                p = tmp.split(",")
                try:
                    pc = Packet(int(p[0]), int(p[1]), deque([int(_i) for _i in p[2:]]))
                except Exception:
                    self._log.exception("Failed to parse packet: %s", tmp)
                    continue
                # Plain FIFO: packets must be handled in the order they came
                # in, or a quick on/off can end up applied as off/on.
                self.receiveQueue.put_nowait(pc)

    async def _comparePacket(self, rpck: str) -> bool:
        if not self.packetToWaitFor:
            return True
        received_parts = rpck.split(",")
        expected_parts = self.packetToWaitFor.split(",")
        if received_parts[: len(expected_parts)] == expected_parts:
            if self.packetWaiter is not None and not self.packetWaiter.done():
                self.packetWaiter.set_result(rpck)
        # Every frame is handled, also while waiting for a specific reply:
        # dropping the others lost live events (a switch pressed meanwhile).
        return True

    async def waitForPacket(
        self, pstr: str, msg: str | None = None, timeout: float = WAIT_TIMEOUT
    ) -> str | None:
        """Wait for a certain packet (raises TimeoutError after `timeout` s).

        Optionally send a message while holding the packet wait lock so fast
        replies cannot arrive before the waiter is installed.
        """
        async with self.packetLock:
            waiter = asyncio.get_running_loop().create_future()
            self.packetWaiter = waiter
            self.packetToWaitFor = pstr
            try:
                if msg is not None:
                    await self.write(msg)
                return await asyncio.wait_for(waiter, timeout)
            finally:
                if self.packetWaiter is waiter:
                    self.packetWaiter = None
                    self.packetToWaitFor = None

    async def _handleTask(self) -> None:
        """handler task."""
        queue = self.receiveQueue
        while True:
            pc = await queue.get()
            try:
                self._log.debug("WX: %s", pc)
                await self._handlePacket(pc)
            except asyncio.CancelledError:
                raise
            except Exception:
                self._log.exception("Unhandled packet handler failure")

    async def _handlePacket(self, packet: Packet) -> None:
        if packet.cmdCode == 66 and packet.method == 6 and packet.data:
            # Master-task state ('B' 0x42), answer to [213,6] and pushed.
            self.master_state = packet.data[0]
            self._notify_connection(self.connected)
            return
        if packet.cmdCode == 17:
            # [17,<code>,...] error reply. 0x80 database not ready, 0x83 unit
            # status unavailable: the sweep asks again.
            if packet.method in STATUS_RETRY_ERRORS:
                self._status_errors = getattr(self, "_status_errors", 0) + 1
            self._log.debug("Gateway error reply: %s", packet)
            return
        if packet.cls is None:
            self._log.debug(f"Ignoring packet: {packet}")
            return
        if isinstance(packet.cls, EV_CLIENTCONNECTSET_3):
            return
        if isinstance(packet.cls, EV_HEARTBEATSTATUS_1):
            self.heartbeatReceived.set()
            return
        if isinstance(packet.cls, EV_NODEDATABASEINFO_0):
            self.numNodes = packet.cls.numNode
            if not getattr(self, "_bus_scanning", False):
                return  # a count query, not a scan: nothing to enumerate
            # Ask for each node in a separate task: waiting for replies inside
            # the handler task would block every other packet meanwhile.
            task = asyncio.create_task(self._request_nodes(packet.cls.numNode))
            self._node_tasks = getattr(self, "_node_tasks", set())
            self._node_tasks.add(task)
            task.add_done_callback(self._node_tasks.discard)
            return
        if isinstance(packet.cls, EV_NODEDATABASEINFO_1):
            if packet.cls.address not in self.nodes:
                self.nodes[packet.cls.address] = Node(
                    name=packet.cls.nodeName,
                    installation_id=self.installation_id or f"{self.host}:{self.port}",
                    address=packet.cls.address,
                    index=packet.cls.index,
                    nodeType=packet.cls.nodeType,
                    numUnits=packet.cls.numUnits,
                    physicalAddress=None,
                    softwareVersion=None,
                    writer=self.write,
                    pwaiter=self.waitForPacket,
                    connected=lambda: self.connected,
                )
                # await self.nodes[packet.cls.address].load()
            return
        if hasattr(packet.cls, "address") and packet.cls.address in self.nodes:
            self.nodes[packet.cls.address].last_seen = time.time()
            await self.nodes[packet.cls.address].handlePacket(packet.cls)
            return
        self._log.debug(f"Ignoring packet: {packet}")
