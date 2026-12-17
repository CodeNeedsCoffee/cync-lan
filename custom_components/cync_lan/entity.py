"""Base entity: one entity per (device, sub_id), updated by pushed events."""
from __future__ import annotations

from typing import Any, Dict

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import (
    CONNECTION_BLUETOOTH,
    CONNECTION_NETWORK_MAC,
    DeviceInfo,
)
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from . import CyncLanConfigEntry
from .client import CyncLanCommandError, CyncLanError
from .const import DOMAIN, MANUFACTURER, signal_connection, signal_device


def entities_of_kind(entry: CyncLanConfigEntry, kind: str):
    """(device, sub_id) pairs for every entity of this kind on the bridge."""
    for dev in entry.runtime_data.devices.values():
        if dev.get("kind") == kind:
            for sub_id in sorted(dev["entities"]):
                yield dev, sub_id


class CyncLanEntity(Entity):
    """Shared plumbing for lights, switches and fans."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, entry: CyncLanConfigEntry, device: Dict[str, Any], sub_id: int):
        self._entry = entry
        self._device_id = device["device_id"]
        self._sub_id = sub_id
        home = device.get("home_id")
        self._attr_unique_id = f"{home}-{self._device_id}-{sub_id}"
        if sub_id == 0 or len(device["entities"]) == 1:
            self._attr_name = None  # the entity takes the device name: light.desk_light
        else:
            self._attr_name = device["entities"][sub_id].get("name") or f"Outlet {sub_id}"
        connections = set()
        if device.get("mac"):
            connections.add((CONNECTION_BLUETOOTH, device["mac"]))
        if device.get("wifi_mac"):
            connections.add((CONNECTION_NETWORK_MAC, device["wifi_mac"]))
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{home}-{self._device_id}")},
            connections=connections,
            name=device.get("name"),
            manufacturer=MANUFACTURER,
            model=device.get("model"),
            sw_version=device.get("firmware"),
        )

    @property
    def device(self) -> Dict[str, Any]:
        return self._entry.runtime_data.devices[self._device_id]

    @property
    def cync_state(self) -> Dict[str, Any]:
        ent = self.device["entities"].get(self._sub_id) or {}
        return ent.get("state") or {}

    @property
    def available(self) -> bool:
        return self._entry.runtime_data.client.connected and bool(self.device.get("online"))

    async def async_added_to_hass(self) -> None:
        entry_id = self._entry.entry_id
        self.async_on_remove(
            async_dispatcher_connect(self.hass, signal_device(entry_id, self._device_id), self.async_write_ha_state)
        )
        self.async_on_remove(
            async_dispatcher_connect(self.hass, signal_connection(entry_id), self.async_write_ha_state)
        )

    async def _command(self, action: str, **fields: Any) -> None:
        try:
            await self._entry.runtime_data.client.command(self._device_id, self._sub_id, action, **fields)
        except CyncLanCommandError as err:
            raise HomeAssistantError(f"{self.device.get('name')}: {err.message} ({err.code})") from err
        except CyncLanError as err:
            raise HomeAssistantError(f"{self.device.get('name')}: {err}") from err
