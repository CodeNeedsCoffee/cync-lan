"""Diagnostics: bridge info and the device snapshot, token redacted."""
from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_TOKEN
from homeassistant.core import HomeAssistant

from . import CyncLanConfigEntry

TO_REDACT = {CONF_TOKEN, "mac", "wifi_mac", "id"}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: CyncLanConfigEntry) -> dict[str, Any]:
    data = entry.runtime_data
    return {
        "entry": async_redact_data(dict(entry.data), TO_REDACT),
        "connected": data.client.connected,
        "bridge_version": data.client.bridge_version,
        "bridge": async_redact_data(data.bridge, TO_REDACT),
        "devices": async_redact_data(list(data.devices.values()), TO_REDACT),
    }
