from __future__ import annotations
from typing import Awaitable, Callable, TYPE_CHECKING
import logging
import time
from .protocol import (
    EV_UNITDUOSWITCHSTATUS_0,
    EV_UNITDIMSTATUS_0,
    EV_UNITSWITCHSTATUS_0,
    EV_UNITSENSSTATUS_0,
    EV_UNITSENSSTATUS_1,
    EV_UNITCONTROLSTATUS_0,
    EV_UNITMACROCOMMAND_0,
    EV_UNITAUDIOEXTSTATUS_0,
    SwitchStatus,
    calc_value,
)

if TYPE_CHECKING:
    from .node import Node
    from .protocol import BaseMessage


class BaseUnit:
    _unitType: int = 0
    _available: bool = False
    name: str = ""
    unit: int = 0
    # available: bool = False
    device_class: str = ""
    friendly_name: str | None = None

    def __init__(
        self,
        node: Node,
        name: str,
        unit: int,
        device_class: str,
        writer: Callable[[str], Awaitable[None]],
        friendly_name: str | None = None,
    ) -> None:
        self._log = logging.getLogger("pyduotecno-unit")
        self._on_status_update: list[Callable[[], Awaitable[None]]] = []
        self.node = node
        self.name = name
        self.friendly_name = friendly_name
        self.unit = unit
        self.device_class = device_class
        self.writer = writer
        self._log.info(
            f"New Unit: '{self.node.name}' => '{self.name}' = {type(self).__name__}"
        )

    async def enable(self) -> None:
        await self._update({"available": True})

    async def disable(self) -> None:
        await self._update({"available": False})

    def is_available(self) -> bool:
        return self._available

    def get_node_address(self) -> int:
        return self.node.get_address()

    def get_node_name(self) -> str:
        return self.node.get_name()

    def get_name(self) -> str:
        return self.name

    def get_display_name(self) -> str:
        if self.friendly_name:
            return self.friendly_name
        return self.name

    def get_number(self) -> int:
        return self.unit

    def on_status_update(self, meth: Callable[[], Awaitable[None]]) -> None:
        self._on_status_update.append(meth)

    def remove_status_update(self, meth: Callable[[], Awaitable[None]]) -> None:
        """Unregister a callback added with on_status_update (no-op if absent)."""
        try:
            self._on_status_update.remove(meth)
        except ValueError:
            pass

    def __repr__(self) -> str:
        items = []
        for k, v in self.__dict__.items():
            if k not in ["_log", "writer", "node"]:
                items.append(f"{k} = {v!r}")
        return "{}[{}]".format(type(self), ", ".join(items))

    async def handlePacket(self, packet: BaseMessage) -> None:
        self._log.debug(f"Unhandled unit packet: {packet}")

    async def requestStatus(self) -> None:
        if self._unitType:
            await self.writer(
                f"[209,3,{self.node.address},{self.unit},{self._unitType}]"
            )

    async def _update(self, data: dict[str, str | int | float | bool]) -> None:
        changed = False
        if not self._available and self.node.is_connected():
            # Any status from the unit itself proves it is reachable: show it
            # straight away instead of waiting for the whole sweep to finish.
            data = {**data, "available": True}
        missing = object()
        for key, new_val in data.items():
            cur_val = getattr(self, f"_{key}", missing)
            if cur_val is missing or cur_val != new_val:
                setattr(self, f"_{key}", new_val)
                changed = True
        if changed:
            # Copy: a callback may unregister itself. One failing listener
            # must not stop the others or the packet handler.
            for m in list(self._on_status_update):
                try:
                    await m()
                except Exception:
                    self._log.exception("Status update callback failed for %s", self.name)


SENSOR_TYPES = {0: "temperature", 1: "ph", 2: "lux", 3: "ampere"}


class SensUnit(BaseUnit):
    _unitType: int = 4
    # What the sensor measures: config & 3 (0 temperature, 1 pH, 2 lux,
    # 3 ampere). Known from nodedatabase unitConfig before any status arrives.
    sensor_type: int = 0
    _control: int = 0  # thermostat switched on (1) or off (0)
    _state: int = 0  # 0 idle, 1 heating, 2 cooling (0 while switched off)
    _preset: int = 0
    _cur_temp: float | None = None
    _setp_sun: float | None = None
    _setp_hsun: float | None = None
    _setp_moon: float | None = None
    _setp_hmoon: float | None = None
    _offset: float | None = None
    _swing_angle: float | None = None
    _working_mode: float | None = None
    _fan_speed: float | None = None
    _swing_mode: float | None = None
    _mode: int = 0

    async def handlePacket(self, packet: BaseMessage) -> None:
        if isinstance(packet, EV_UNITSENSSTATUS_0) or isinstance(
            packet, EV_UNITSENSSTATUS_1
        ):
            tmp: dict[str, str | int | float] = {}
            self.sensor_type = packet.config & 3
            tmp["control"] = packet.controlState
            if packet.controlState == 0:
                tmp["state"] = 0
            else:
                tmp["state"] = packet.state
            tmp["preset"] = packet.preset
            tmp["cur_temp"] = packet.value
            tmp["setp_sun"] = packet.sun
            tmp["setp_hsun"] = packet.halfsun
            tmp["setp_moon"] = packet.moon
            tmp["setp_hmoon"] = packet.halfmoon
            if isinstance(packet, EV_UNITSENSSTATUS_1):
                tmp["offset"] = packet.offset
                tmp["swing_angle"] = packet.swing
                tmp["working_mode"] = packet.workingMode
                tmp["fan_speed"] = packet.fanSpeed
                tmp["swing_mode"] = packet.swingMode
            await self._update(tmp)
            return
        if isinstance(packet, EV_UNITMACROCOMMAND_0):
            if packet.event == 9:
                await self._update({"state": packet.state})
            elif packet.event == 10:
                await self._update({"mode": packet.state})
            # TODO event 11
            elif packet.event == 12:
                await self._update({"working_mode": packet.state})
            elif packet.event == 13:
                await self._update({"fan_speed": packet.state})
            # TODO event 14
            elif packet.event == 15:
                await self._update({"swing_mode": packet.state})
            # What each sensor event number means is not documented (the
            # gateway only forwards it from the node), so follow every one
            # with a full status request: that answer carries on/off and
            # idle/heating/cooling unambiguously.
            try:
                await self.requestStatus()
            except ConnectionError:
                pass
            return
        await super().handlePacket(packet)

    async def set_preset(self, preset: int) -> None:
        await self.writer(f"[136,13,{self.node.address},{self.unit},{preset}]")

    async def turn_off(self) -> None:
        await self.writer(f"[136,3,{self.node.address},{self.unit},0]")

    async def turn_on(self) -> None:
        await self.writer(f"[136,3,{self.node.address},{self.unit},1]")

    async def set_temp(self, temp: float) -> None:
        # round(): 21.3 * 10 is 212.999..., which int() would send as 21.2.
        # Signed 16-bit like the status frames, so sub-zero setpoints work.
        value = int(round(temp * 10)) & 0xFFFF
        msb, lsb = value >> 8, value & 0xFF
        await self.writer(
            f"[136,1,{self.node.address},{self.unit},{self._preset},{msb},{lsb}]"
        )

    def get_state(self) -> int:
        return self._state

    def is_control_on(self) -> bool:
        """Thermostat switched on (it may still be idle at its setpoint)."""
        return self._control != 0

    def get_working_mode(self) -> float | None:
        """HVAC working mode from extended status (1 heating, 2 cooling), if any."""
        return self._working_mode

    def get_cur_temp(self) -> float | None:
        return self._cur_temp

    def get_target_temp(self) -> float | None:
        if self._preset == 0:
            return self._setp_sun
        elif self._preset == 1:
            return self._setp_hsun
        elif self._preset == 2:
            return self._setp_moon
        else:
            return self._setp_hmoon

    def get_preset(self) -> int:
        return self._preset

    def get_setpoints(self) -> dict[str, float | None]:
        """Setpoint of every preset (the thermostat switches between them)."""
        return {
            "sun": self._setp_sun,
            "half_sun": self._setp_hsun,
            "moon": self._setp_moon,
            "half_moon": self._setp_hmoon,
        }

    def get_sensor_type(self) -> str:
        """'temperature', 'ph', 'lux' or 'ampere'."""
        return SENSOR_TYPES.get(self.sensor_type, "temperature")


class DimUnit(BaseUnit):
    _unitType: int = 1
    _state: int = 0
    _value: int = 0
    # DALI (only on a DALI Dim Master module listed in config/daligroups.json):
    # a lamp has dali_address 0-63, a group unit dali_group 0-15. The module
    # keeps lamp and group states apart, so a live change is mirrored: a group
    # sets its member lamps, a lamp recomputes the groups it belongs to.
    dali_address: int | None = None
    dali_group: int | None = None
    _dali_syncing: bool = False

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.dali_members: list[DimUnit] = []  # group unit: its lamps
        self.dali_in_groups: list[DimUnit] = []  # lamp: its group units

    async def handlePacket(self, packet: BaseMessage) -> None:
        live = self._available
        before = (self._state, self._value)
        if isinstance(packet, EV_UNITDIMSTATUS_0):
            await self._update({"state": packet.state, "value": packet.dimValue})
        elif isinstance(packet, EV_UNITMACROCOMMAND_0):
            if packet.event == 6:
                await self._update({"state": packet.state})
            elif packet.event == 8:
                await self._update({"value": calc_value(packet.code1, packet.code2)})
        else:
            await super().handlePacket(packet)
            return
        if live and (self._state, self._value) != before:
            await self._dali_propagate()

    async def _dali_propagate(self) -> None:
        if self._dali_syncing:
            return
        for lamp in self.dali_members:
            await lamp._dali_mirror(self._state, self._value, origin=self)
        for group in self.dali_in_groups:
            await group._dali_recompute()

    async def _dali_mirror(self, state: int, value: int, origin: DimUnit) -> None:
        """Show the state its group was switched to (display only)."""
        self._dali_syncing = True
        try:
            await self._update({"state": state, "value": value})
        finally:
            self._dali_syncing = False
        for group in self.dali_in_groups:
            if group is not origin:
                await group._dali_recompute()

    async def _dali_recompute(self) -> None:
        """A group is on when any member lamp is on, at the highest level."""
        if not self.dali_members:
            return
        on = [m for m in self.dali_members if m.is_on()]
        update: dict[str, int] = {"state": 1 if on else 0}
        if on:
            update["value"] = max(m._value for m in on)
        self._dali_syncing = True
        try:
            await self._update(update)
        finally:
            self._dali_syncing = False

    def is_on(self) -> bool:
        if self._state == 0:
            return False
        return True

    def is_on_timer(self) -> bool:
        return self.is_on() and self._state == SwitchStatus.PIRTIMED.value

    def get_dimmer_state(self) -> int:
        return self._value

    async def set_dimmer_state(self, value: int | None = None) -> None:
        # val > 0 => turn on
        # val 0 but not None => turn off
        # val = None => restore
        if value and value > 0:
            # set state and turn on
            await self.writer(f"[162,10,{self.node.address},{self.unit}]")
            await self.writer(f"[162,3,{self.node.address},{self.unit},{value}]")
        elif value is not None:
            # turn off
            await self.writer(f"[162,9,{self.node.address},{self.unit}]")
        else:
            # send turn on (restore state)
            await self.writer(f"[162,10,{self.node.address},{self.unit}]")


class SwitchUnit(BaseUnit):
    _unitType: int = 2
    _state: int = 0

    async def handlePacket(self, packet: BaseMessage) -> None:
        if isinstance(packet, EV_UNITSWITCHSTATUS_0):
            await self._update({"state": packet.state})
            return
        if isinstance(packet, EV_UNITMACROCOMMAND_0):
            if packet.event == 5:
                # pir timed
                await self._update({"state": 2})
            else:
                await self._update({"state": packet.state})
            return
        await super().handlePacket(packet)

    def is_on(self) -> bool:
        if self._state == 0:
            return False
        return True

    def is_on_timer(self) -> bool:
        return self.is_on() and self._state == SwitchStatus.PIRTIMED.value

    async def turn_on(self) -> None:
        """Switch on."""
        await self.writer(f"[163,3,{self.node.address},{self.unit}]")

    async def turn_off(self) -> None:
        """Switch off."""
        await self.writer(f"[163,2,{self.node.address},{self.unit}]")


class DuoswitchUnit(BaseUnit):
    """Motor. State: 0 idle (position unknown, e.g. stopped half-way),
    1 closed, 2 open, 3 closing, 4 opening."""

    _unitType: int = 8
    _state: int = 0

    async def handlePacket(self, packet: BaseMessage) -> None:
        if isinstance(packet, EV_UNITDUOSWITCHSTATUS_0):
            await self._update({"state": packet.state})
            return
        await super().handlePacket(packet)

    def is_opening(self) -> bool:
        if self._state == 4:
            return True
        return False

    def is_closing(self) -> bool:
        if self._state == 3:
            return True
        return False

    def is_closed(self) -> bool | None:
        """True closed, False open or moving, None when the position is unknown."""
        if self._state == 1:
            return True
        if self._state in (2, 3, 4):
            return False
        return None

    async def open(self) -> None:
        """Move up."""
        await self.stop()
        await self.writer(f"[182,4,{self.node.address},{self.unit}]")

    async def close(self) -> None:
        """Move down."""
        await self.stop()
        await self.writer(f"[182,5,{self.node.address},{self.unit}]")

    async def stop(self) -> None:
        """Stop the motor."""
        await self.writer(f"[182,3,{self.node.address},{self.unit}]")


class VirtualUnit(BaseUnit):
    """Virtual unit. Stateful: a press ([168,2]) toggles the stored bit.

    Garage tracer (2026-11-23) and Studio's live bus: the unit answers a press,
    or a binding that sets it, with [69,0,node,unit,3,<new state>]. Event 2 is
    the answer to [168,3] ("set"), which does not move the bit a press toggles,
    and a status poll of a virtual is not reliable once the unit has answered
    for itself. So: event 3 is the truth; polls only seed the value until the
    first event-3 answer of this connection.
    """

    _unitType: int = 7
    _status: int = 0
    _learned: bool = False  # an event-3 answer arrived on this connection
    is_mood: bool = False
    # Users may switch it (moods.json / nodedatabase "userAdjustable").
    user_adjustable: bool = False

    async def handlePacket(self, packet: BaseMessage) -> None:
        if isinstance(packet, EV_UNITCONTROLSTATUS_0):
            if not self._learned:
                await self._update({"status": packet.status})
            return
        if isinstance(packet, EV_UNITMACROCOMMAND_0):
            if packet.event == 3:
                self._learned = True
                await self._update({"status": 1 if packet.state else 0})
            elif packet.event != 2:
                # Other events: no tracer evidence either way, keep the old
                # behaviour (follow the state they carry).
                await self._update({"status": packet.state})
            return
        await super().handlePacket(packet)

    async def disable(self) -> None:
        # A new connection starts from a fresh poll again.
        self._learned = False
        await super().disable()

    def is_on(self) -> bool:
        # Control units report 2 = error (check failed with its timer running).
        return self._status == 1

    def is_error(self) -> bool:
        return self._status == 2

    async def set_state(self, on: bool) -> None:
        """Switch the virtual on or off. There is no plain "set" that bindings
        react to ([168,3] does not move the bit), so press only when the
        known state differs, like Studio (garage-tested 2026-11-23)."""
        if self.is_on() != bool(on):
            await self.press()

    async def press(self) -> None:
        """Short press (function 2, Puls): toggles the virtual and fires its
        bindings / mood, exactly like a button on the bus."""
        await self.writer(f"[168,2,{self.node.address},{self.unit}]")


class ControlUnit(VirtualUnit):
    """Control unit (an input: button, PIR, contact). Unlike a virtual, every
    event carries the input's real state (E02 "short press + state" is what
    detectors use), and its status poll is the normal status. Status 2 means
    error (check failed with its timer running)."""

    _unitType: int = 3
    # Duotecno's long-press threshold (binding reference: "Long (>= 0.8 s)").
    LONG_PRESS = 0.8

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._event_listeners: list[Callable[[str], None]] = []
        self._pressed_at: float | None = None

    def on_event(self, callback: Callable[[str], None]) -> None:
        """callback(event) for live input changes: "pressed", "released",
        then "short_press" or "long_press" (held >= LONG_PRESS s)."""
        self._event_listeners.append(callback)

    def remove_event(self, callback: Callable[[str], None]) -> None:
        try:
            self._event_listeners.remove(callback)
        except ValueError:
            pass

    async def handlePacket(self, packet: BaseMessage) -> None:
        if isinstance(packet, EV_UNITCONTROLSTATUS_0):
            await self._set_input(packet.status)
            return
        if isinstance(packet, EV_UNITMACROCOMMAND_0):
            await self._set_input(packet.state)
            return
        await BaseUnit.handlePacket(self, packet)

    async def _set_input(self, status: int) -> None:
        # Only live changes are events: the first answer after a (re)connect
        # (unit not yet available) just sets the state.
        live = self._available
        before = self._status
        await self._update({"status": status})
        if not live or status == before:
            return
        now = time.monotonic()
        events: list[str] = []
        if status == 1:
            self._pressed_at = now
            events.append("pressed")
        elif status == 0 and before == 1:
            events.append("released")
            if self._pressed_at is not None:
                held = now - self._pressed_at
                events.append("long_press" if held >= self.LONG_PRESS else "short_press")
            self._pressed_at = None
        for event in events:
            for callback in list(self._event_listeners):
                try:
                    callback(event)
                except Exception:  # noqa: BLE001
                    self._log.exception("Event listener failed for %s", self.name)


class AudioExtUnit(BaseUnit):
    """Extended audio unit ("Audio", type 5, HC4): up to 4 destination slots
    (speaker zones), each with a source (0-7) and a volume (0-100).

    Reading the status is confirmed on Home. The commands (FC 208) come from
    the decompiled gateway firmware and have NOT been sent to real hardware
    yet: callers should keep them behind an explicit opt-in.
    """

    _unitType: int = 5
    _sources: tuple = (None, None, None, None)
    _volumes: tuple = (None, None, None, None)
    _selected: int | None = None

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        # From the gateway's config/audio.json: [{"slot": 0, "name": "Lounge",
        # "max_volume": 100}] ([] = no speakers configured), None = unknown.
        self.destinations: list[dict] | None = None
        self.source_names: dict[int, str] = {}

    async def handlePacket(self, packet: BaseMessage) -> None:
        if isinstance(packet, EV_UNITAUDIOEXTSTATUS_0):
            await self._update(
                {
                    "sources": tuple(packet.sources),
                    "volumes": tuple(packet.volumes),
                    "selected": packet.selected,
                }
            )
            return
        await super().handlePacket(packet)

    def get_source(self, slot: int) -> int | None:
        return self._sources[slot] if 0 <= slot < len(self._sources) else None

    def get_volume(self, slot: int) -> int | None:
        return self._volumes[slot] if 0 <= slot < len(self._volumes) else None

    def is_playing(self, slot: int) -> bool:
        """A destination plays when a source is set for it."""
        return self.get_source(slot) is not None

    def _cmd(self, sub: int, slot: int, *args: int) -> str:
        parts = [208, sub, self.node.address, self.unit, slot, *args]
        return "[" + ",".join(str(int(p)) for p in parts) + "]"

    async def destination_on(self, slot: int) -> None:
        await self.writer(self._cmd(4, slot))

    async def destination_off(self, slot: int) -> None:
        await self.writer(self._cmd(5, slot))

    async def volume_up(self, slot: int) -> None:
        await self.writer(self._cmd(8, slot))

    async def volume_down(self, slot: int) -> None:
        await self.writer(self._cmd(9, slot))

    async def set_volume(self, slot: int, volume: int) -> None:
        await self.writer(self._cmd(0x0C, slot, max(0, min(100, int(volume)))))

    async def select_source(self, slot: int, source: int) -> None:
        # Argument order (destination, source) is inferred from the binding
        # editor; the firmware notes only name the source.
        await self.writer(self._cmd(1, slot, source))
