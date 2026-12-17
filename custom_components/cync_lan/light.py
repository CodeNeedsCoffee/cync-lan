"""Cync lights."""
from __future__ import annotations

from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_EFFECT,
    ATTR_RGB_COLOR,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import CyncLanConfigEntry
from .entity import CyncLanEntity, entities_of_kind

# effect name the bridge uses to stop a show
EFFECT_STOP = "stop"


def to_ha_brightness(cync: int) -> int:
    """Cync 0-100 -> HA 0-255 (1-100 never rounds down to 0, which HA reads as off)."""
    return max(1, round(cync * 255 / 100)) if cync else 0


def to_cync_brightness(ha: int) -> int:
    """HA 0-255 -> Cync 0-100, keeping any non-zero value on."""
    return max(1, round(ha * 100 / 255)) if ha else 0


async def async_setup_entry(
    hass: HomeAssistant, entry: CyncLanConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities(CyncLanLight(entry, dev, sub_id) for dev, sub_id in entities_of_kind(entry, "light"))


class CyncLanLight(CyncLanEntity, LightEntity):
    def __init__(self, entry, device, sub_id):
        super().__init__(entry, device, sub_id)
        caps = device.get("capabilities", {})
        modes = set()
        if caps.get("rgb"):
            modes.add(ColorMode.RGB)
        if caps.get("color_temp"):
            modes.add(ColorMode.COLOR_TEMP)
            self._attr_min_color_temp_kelvin = caps.get("min_kelvin", 2000)
            self._attr_max_color_temp_kelvin = caps.get("max_kelvin", 7000)
        if not modes:
            modes.add(ColorMode.BRIGHTNESS if caps.get("brightness", True) else ColorMode.ONOFF)
        self._attr_supported_color_modes = modes
        effects = [e for e in caps.get("effects") or [] if e != EFFECT_STOP]
        if effects:
            self._attr_effect_list = effects
            self._attr_supported_features = LightEntityFeature.EFFECT

    @property
    def is_on(self) -> bool | None:
        return self.cync_state.get("on")

    @property
    def brightness(self) -> int | None:
        bri = self.cync_state.get("brightness")
        return None if bri is None else to_ha_brightness(bri)

    @property
    def color_mode(self) -> ColorMode:
        modes = self._attr_supported_color_modes
        mode = self.cync_state.get("color_mode")
        if mode == "rgb" and ColorMode.RGB in modes:
            return ColorMode.RGB
        if mode == "color_temp" and ColorMode.COLOR_TEMP in modes:
            return ColorMode.COLOR_TEMP
        # unknown yet: report the first mode the light supports
        for preferred in (ColorMode.COLOR_TEMP, ColorMode.RGB, ColorMode.BRIGHTNESS, ColorMode.ONOFF):
            if preferred in modes:
                return preferred
        return ColorMode.ONOFF

    @property
    def color_temp_kelvin(self) -> int | None:
        return self.cync_state.get("kelvin")

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        rgb = self.cync_state.get("rgb")
        return tuple(rgb) if rgb else None

    @property
    def effect(self) -> str | None:
        effect = self.cync_state.get("effect")
        return None if effect in (None, EFFECT_STOP) else effect

    async def async_turn_on(self, **kwargs: Any) -> None:
        fields: dict[str, Any] = {}
        if ATTR_BRIGHTNESS in kwargs:
            fields["brightness"] = to_cync_brightness(kwargs[ATTR_BRIGHTNESS])
        if ATTR_EFFECT in kwargs:
            fields["effect"] = kwargs[ATTR_EFFECT]
        elif ATTR_COLOR_TEMP_KELVIN in kwargs:
            fields["kelvin"] = int(kwargs[ATTR_COLOR_TEMP_KELVIN])
        elif ATTR_RGB_COLOR in kwargs:
            fields["rgb"] = list(kwargs[ATTR_RGB_COLOR])
        if fields.get("brightness") == 0:
            await self._command("turn_off")
            return
        await self._command("turn_on", **fields)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._command("turn_off")
