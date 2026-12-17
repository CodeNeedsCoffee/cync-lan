"""Where device state goes: a hub that fans every change out to MQTT and/or other state sinks.

The core (devices, sessions, server) talks only to ``SinkHub``. The hub records the change on the entity model
(``cync_lan.state``), then:
  * MQTT, if enabled, gets the same calls it always did (the MQTT client publishes; its own model writes are
    idempotent repeats of the hub's),
  * every other ``StateSink`` (the local API) gets a transport-neutral notification.
A failing sink is logged and never stops the others or the caller.
"""
from __future__ import annotations

import asyncio
import logging
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    List,
    Optional,
    Protocol,
    Tuple,
    runtime_checkable,
)

from cync_lan import state as st
from cync_lan.const import CYNC_LOG_NAME
from cync_lan.structs import FanSpeed

if TYPE_CHECKING:
    from cync_lan.devices import CyncDevice
    from cync_lan.mqtt_client import MQTTClient
    from cync_lan.structs import EntityState

logger = logging.getLogger(CYNC_LOG_NAME)

# bridge status key -> MQTT topic suffix under "<topic>/status/bridge/"
BRIDGE_MQTT_TOPICS: Dict[str, str] = {
    "tcp_devices_connected": "tcp_devices/connected",
    "apps_connected": "apps/connected",
    "tcp_server_running": "tcp_server/running",
}


@runtime_checkable
class StateSink(Protocol):
    """A non-MQTT consumer of device state (for example the local WebSocket API)."""

    async def entity_changed(self, node: "CyncDevice", sub_id: int, extra: Optional[Dict[str, Any]] = None) -> None:
        """The entity's model changed; read it with ``state.entity_snapshot``. ``extra`` overrides snapshot keys."""

    async def availability_changed(self, node: "CyncDevice", online: bool) -> None:
        """The node went online / offline."""

    async def bridge_status(self, key: str, value: Any) -> None:
        """A bridge-level status value changed (see ``BRIDGE_MQTT_TOPICS`` for the keys)."""


class SinkHub:
    lp = "SinkHub:"

    def __init__(self, mqtt: Optional["MQTTClient"] = None, sinks: Optional[List[StateSink]] = None):
        self.mqtt = mqtt
        self.sinks: List[StateSink] = list(sinks or [])
        # set by nCyncServer when it takes this hub; used to resolve device IDs
        self.server: Optional[Any] = None

    def add_sink(self, sink: StateSink) -> None:
        self.sinks.append(sink)

    async def aclose(self) -> None:
        """Shut down the sinks that run their own tasks (optional ``aclose`` on a sink). MQTT is stopped elsewhere."""
        for sink in list(self.sinks):
            close = getattr(sink, "aclose", None)
            if close is None:
                continue
            try:
                await close()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(f"{self.lp} closing sink {type(sink).__name__} failed")

    @property
    def topic(self) -> Optional[str]:
        return self.mqtt.topic if self.mqtt else None

    def _node(self, device_id: int) -> Optional["CyncDevice"]:
        return self.server.node_devices.get(device_id) if self.server is not None else None

    async def _notify(self, method: str, *args) -> None:
        for sink in list(self.sinks):
            try:
                await getattr(sink, method)(*args)
            except asyncio.CancelledError:
                raise
            except Exception:
                # a broken consumer must not stop device handling or the other sinks
                logger.exception(f"{self.lp} sink {type(sink).__name__}.{method} failed")

    async def _entity_changed(self, node: "CyncDevice", sub_id: Optional[int], extra: Optional[Dict[str, Any]] = None):
        await self._notify("entity_changed", node, sub_id if sub_id is not None else 0, extra)

    # ---- availability -------------------------------------------------------------------------------------------
    async def pub_online(self, device_id: int, status: bool) -> bool:
        ok = True
        if self.mqtt:
            ok = await self.mqtt.pub_online(device_id, status)
        node = self._node(device_id)
        if node is not None:
            await self._notify("availability_changed", node, status)
        return ok

    # ---- confirmed changes (device acks) ------------------------------------------------------------------------
    async def update_entity_power(self, node: "CyncDevice", state: int, sub_id: Optional[int] = None) -> bool:
        if st.apply_power(node, state, sub_id) is None:
            return False
        ok = await self.mqtt.update_entity_power(node, state, sub_id) if self.mqtt else True
        await self._entity_changed(node, sub_id)
        return ok

    async def update_brightness(self, node: "CyncDevice", bri: int, sub_id: Optional[int] = None) -> bool:
        if st.apply_brightness(node, bri, sub_id) is None:
            return False
        ok = await self.mqtt.update_brightness(node, bri, sub_id) if self.mqtt else True
        await self._entity_changed(node, sub_id)
        return ok

    async def update_temperature(self, node: "CyncDevice", temp: int, sub_id: Optional[int] = None) -> bool:
        if st.apply_temperature(node, temp, sub_id) is None:
            return False
        ok = await self.mqtt.update_temperature(node, temp, sub_id) if self.mqtt else True
        await self._entity_changed(node, sub_id)
        return ok

    async def update_rgb(
        self, node: "CyncDevice", rgb: Tuple[Optional[int], Optional[int], Optional[int]], sub_id: Optional[int] = None
    ) -> bool:
        if st.apply_rgb(node, rgb, sub_id) is None:
            return False
        ok = await self.mqtt.update_rgb(node, rgb, sub_id) if self.mqtt else True
        await self._entity_changed(node, sub_id)
        return ok

    async def update_effect(self, node: "CyncDevice", effect: Optional[str], sub_id: Optional[int] = None) -> bool:
        node.online = True
        ok = await self.mqtt.update_effect(node, effect, sub_id) if self.mqtt else True
        await self._entity_changed(node, sub_id, {"on": True, "effect": effect})
        return ok

    async def update_fan_percent(self, node: "CyncDevice", perc: int) -> bool:
        if st.apply_fan_percent(node, perc) is None:
            if self.mqtt:  # keep the MQTT client's own warning for non-fan devices
                return await self.mqtt.update_fan_percent(node, perc)
            return False
        ok = await self.mqtt.update_fan_percent(node, perc) if self.mqtt else True
        await self._entity_changed(node, 0)
        return ok

    async def update_fan_speed(self, node: "CyncDevice", speed: FanSpeed) -> bool:
        if st.apply_fan_percent(node, speed.to_perc()) is None:
            if self.mqtt:
                return await self.mqtt.update_fan_speed(node, speed)
            return False
        ok = await self.mqtt.update_fan_speed(node, speed) if self.mqtt else True
        await self._entity_changed(node, 0)
        return ok

    # ---- state reported by the device (already on the model) ----------------------------------------------------
    async def parse_entity_state(self, entity_state: "EntityState", from_pkt: Optional[str] = None) -> bool:
        ok = await self.mqtt.parse_entity_state(entity_state, from_pkt=from_pkt) if self.mqtt else True
        node = self._node(entity_state.dev_id)
        if node is not None and entity_state.sub_id in node.entities:
            await self._entity_changed(node, entity_state.sub_id)
        elif not self.mqtt:
            return False
        return ok

    # ---- bridge-level status ------------------------------------------------------------------------------------
    async def bridge_status(self, key: str, value: Any) -> None:
        if self.mqtt:
            suffix = BRIDGE_MQTT_TOPICS[key]
            payload = ("ON" if value else "OFF") if isinstance(value, bool) else str(value)
            await self.mqtt.publish(f"{self.mqtt.topic}/status/bridge/{suffix}", payload.encode())
        await self._notify("bridge_status", key, value)

    # ---- MQTT-only features (the MITM switch lives in Home Assistant via MQTT discovery) ------------------------
    async def add_mitm_button(self, node: "CyncDevice") -> None:
        if self.mqtt:
            await self.mqtt.add_mitm_button(node)

    async def remove_mitm_button(self, node: "CyncDevice") -> None:
        if self.mqtt:
            await self.mqtt.remove_mitm_button(node)

    async def get_startup_topic_state(self, topic_str: str, timeout_seconds: float = 3.0) -> Optional[str]:
        if self.mqtt:
            return await self.mqtt.get_startup_topic_state(topic_str, timeout_seconds)
        return None
