"""Cync LAN: Cync / C by GE devices through a local cync-lan bridge, without MQTT."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .client import CyncLanAuthError, CyncLanClient, CyncLanError
from .const import PLATFORMS, signal_connection, signal_device

_LOGGER = logging.getLogger(__name__)


@dataclass
class CyncLanData:
    """Runtime data of one config entry (one bridge)."""

    client: CyncLanClient
    bridge: Dict[str, Any] = field(default_factory=dict)
    devices: Dict[int, Dict[str, Any]] = field(default_factory=dict)


type CyncLanConfigEntry = ConfigEntry[CyncLanData]


def _index(snapshot: Dict[str, Any]) -> Dict[int, Dict[str, Any]]:
    devices = {}
    for dev in snapshot.get("devices", []):
        dev = dict(dev)
        dev["entities"] = {e["sub_id"]: e for e in dev.get("entities", [])}
        devices[dev["device_id"]] = dev
    return devices


async def async_setup_entry(hass: HomeAssistant, entry: CyncLanConfigEntry) -> bool:
    """Connect to the bridge and set up the platforms."""
    client = CyncLanClient(
        async_get_clientsession(hass), entry.data[CONF_HOST], entry.data[CONF_PORT], entry.data[CONF_TOKEN]
    )
    try:
        snapshot = await client.connect()
    except CyncLanAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except CyncLanError as err:
        raise ConfigEntryNotReady(str(err)) from err

    data = CyncLanData(client=client, bridge=snapshot.get("bridge", {}), devices=_index(snapshot))
    entry.runtime_data = data

    @callback
    def on_snapshot(snap: Dict[str, Any]) -> None:
        """After a reconnect: refresh every device; reload if the bridge now has devices we never created."""
        fresh = _index(snap)
        data.bridge = snap.get("bridge", {})
        if set(fresh) - set(data.devices):
            _LOGGER.info("the cync-lan bridge reports new devices, reloading the integration")
            hass.config_entries.async_schedule_reload(entry.entry_id)
        data.devices.update(fresh)
        for device_id in fresh:
            async_dispatcher_send(hass, signal_device(entry.entry_id, device_id))

    @callback
    def on_event(event: Dict[str, Any]) -> None:
        kind = event.get("event")
        if kind == "bridge_status":
            data.bridge[event["key"]] = event["value"]
            return
        dev = data.devices.get(event.get("device_id"))
        if dev is None:
            return
        if kind == "state_changed":
            ent = dev["entities"].get(event.get("sub_id", 0))
            if ent is not None:
                ent["state"] = event["state"]
        elif kind == "availability_changed":
            dev["online"] = event["online"]
        else:
            return
        async_dispatcher_send(hass, signal_device(entry.entry_id, dev["device_id"]))

    @callback
    def on_connection(connected: bool) -> None:
        async_dispatcher_send(hass, signal_connection(entry.entry_id))

    client.on_snapshot = on_snapshot
    client.on_event = on_event
    client.on_connection = on_connection
    client.start()

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: CyncLanConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.client.close()
    return unloaded
