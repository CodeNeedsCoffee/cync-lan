"""Entity state model helpers shared by every state sink (MQTT, local API).

The ``apply_*`` functions record a confirmed change (a device ack) on the in-memory entity model.
``entity_snapshot`` turns an entity into the transport-neutral dict the local API sends.
Nothing here does I/O.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Dict, Optional, Tuple

from cync_lan.const import CYNC_LOG_NAME, CYNC_MAXK, CYNC_MINK
from cync_lan.effects import effect_from_status
from cync_lan.metadata.model_info import has_capability
from cync_lan.structs import FanSpeed

if TYPE_CHECKING:
    from cync_lan.devices import CyncDevice
    from cync_lan.structs import EntityState

logger = logging.getLogger(CYNC_LOG_NAME)

# Cync "temperature" byte value that means the light is in RGB mode
RGB_MODE_TEMP = 254


def _kelvin_range(node: "CyncDevice") -> Tuple[int, int]:
    min_k, max_k = CYNC_MINK, CYNC_MAXK
    if node.metadata and node.metadata.characteristics:
        if node.metadata.characteristics.min_kelvin:
            min_k = node.metadata.characteristics.min_kelvin
        if node.metadata.characteristics.max_kelvin:
            max_k = node.metadata.characteristics.max_kelvin
    return min_k, max_k


def kelvin_range(node: "CyncDevice") -> Tuple[int, int]:
    """(min, max) Kelvin the device supports."""
    return _kelvin_range(node)


def kelvin2cync(k: int, node: "CyncDevice") -> int:
    """Convert a Kelvin value to Cync white temp (0-100), step size 1."""
    min_k, max_k = _kelvin_range(node)
    if k < min_k:
        return 0
    if k > max_k:
        return 100
    return int(100 / (max_k - min_k) * (k - min_k))


def cync2kelvin(ct: int, node: "CyncDevice") -> int:
    """Convert a Cync white temp (0-100) to Kelvin."""
    min_k, max_k = _kelvin_range(node)
    if ct <= 0:
        return min_k
    if ct >= 100:
        return max_k
    return min_k + int((max_k - min_k) / 100 * ct)


def fan_speed_for(perc: int) -> FanSpeed:
    """Bucket a fan percentage into a preset (same thresholds the MQTT command path uses)."""
    if perc <= 0:
        return FanSpeed.OFF
    if perc <= 25:
        return FanSpeed.LOW
    if perc <= 50:
        return FanSpeed.MEDIUM
    if perc <= 75:
        return FanSpeed.HIGH
    return FanSpeed.MAX


def entity_for(node: "CyncDevice", sub_id: Optional[int]) -> Optional["EntityState"]:
    """The entity for (node, sub_id), or None (logged) when the device never declared it."""
    _id = sub_id if sub_id is not None else 0
    entity = node.entities.get(_id)
    if entity is None:
        logger.warning(
            f"state: device '{node.name}' (ID: {node.id}) has no entity with sub ID {_id}, "
            f"ignoring update (known: {sorted(node.entities)})"
        )
    return entity


def apply_power(node: "CyncDevice", state: int, sub_id: Optional[int] = None) -> Optional["EntityState"]:
    node.online = True
    entity = entity_for(node, sub_id)
    if entity is not None:
        entity.power = state
    return entity


def apply_brightness(node: "CyncDevice", bri: int, sub_id: Optional[int] = None) -> Optional["EntityState"]:
    """Record an ACKed brightness command. A Cync light set to a non-zero brightness is on, and 0 is off (the MQTT
    path has always published ON/OFF this way). Status packets from the mesh do not come through here."""
    node.online = True
    entity = entity_for(node, sub_id)
    if entity is not None:
        entity.brightness = bri
        entity.power = 1 if bri else 0
    return entity


def apply_temperature(node: "CyncDevice", temp: int, sub_id: Optional[int] = None) -> Optional["EntityState"]:
    """Record a white temperature. Returns None when the entity is missing or the device has no tunable white."""
    node.online = True
    entity = entity_for(node, sub_id)
    if entity is None or not node.supports_temperature:
        return None
    entity.temperature = temp
    entity.red = entity.green = entity.blue = 0
    return entity


def apply_rgb(
    node: "CyncDevice", rgb: Tuple[Optional[int], Optional[int], Optional[int]], sub_id: Optional[int] = None
) -> Optional["EntityState"]:
    """Record an RGB colour. Returns None when the entity is missing, the device has no RGB, or rgb is all None."""
    node.online = True
    entity = entity_for(node, sub_id)
    if entity is None or not node.supports_rgb or all(c is None for c in rgb):
        return None
    entity.red, entity.green, entity.blue = rgb
    entity.temperature = RGB_MODE_TEMP
    return entity


def apply_fan_percent(node: "CyncDevice", perc: int) -> Optional["EntityState"]:
    """A fan controller's speed travels as the brightness byte of entity 0."""
    node.online = True
    if not node.is_fan_controller:
        return None
    entity = entity_for(node, 0)
    if entity is not None:
        entity.brightness = max(0, min(100, perc))
    return entity


def entity_kind(node: "CyncDevice") -> str:
    """'fan', 'switch' (plugs, switches) or 'light'. Fan controllers are also switches, so check them first."""
    if node.is_fan_controller:
        return "fan"
    if node.is_plug or node.is_switch:
        return "switch"
    return "light"


def entity_snapshot(node: "CyncDevice", entity: "EntityState") -> Dict[str, Any]:
    """Transport-neutral state of one entity, as the local API sends it."""
    snap: Dict[str, Any] = {"on": bool(entity.power)}
    kind = entity_kind(node)
    if kind == "fan":
        perc = max(0, min(100, entity.brightness if entity.brightness is not None else 0))
        snap["percentage"] = perc
        snap["preset"] = fan_speed_for(perc).value
    elif kind == "light":
        if entity.brightness is not None:
            snap["brightness"] = entity.brightness
        temp = entity.temperature
        if temp is not None:
            if node.supports_rgb and temp == RGB_MODE_TEMP and any(
                c is not None for c in (entity.red, entity.green, entity.blue)
            ):
                snap["color_mode"] = "rgb"
                snap["rgb"] = [entity.red, entity.green, entity.blue]
            elif node.supports_temperature and 0 <= temp <= 100:
                snap["color_mode"] = "color_temp"
                snap["kelvin"] = cync2kelvin(temp, node)
            if node.supports_rgb:
                snap["effect"] = effect_from_status(temp, node.type)
    if has_capability(node, "motion"):
        snap["motion"] = bool(entity.motion)
    return snap
