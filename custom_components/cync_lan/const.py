"""Constants for the Cync LAN integration."""
from homeassistant.const import Platform

DOMAIN = "cync_lan"
DEFAULT_PORT = 23780
MANUFACTURER = "GE / Savant (Cync)"
PLATFORMS = [Platform.LIGHT, Platform.SWITCH, Platform.FAN]


def signal_device(entry_id: str, device_id: int) -> str:
    """Dispatcher signal for state/availability updates of one bridge device."""
    return f"{DOMAIN}_{entry_id}_device_{device_id}"


def signal_connection(entry_id: str) -> str:
    """Dispatcher signal for the bridge link going up/down."""
    return f"{DOMAIN}_{entry_id}_connection"
