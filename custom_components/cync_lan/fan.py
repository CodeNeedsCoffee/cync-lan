"""Cync fan controllers."""
from __future__ import annotations

from typing import Any

from homeassistant.components.fan import FanEntity, FanEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import CyncLanConfigEntry
from .entity import CyncLanEntity, entities_of_kind


async def async_setup_entry(
    hass: HomeAssistant, entry: CyncLanConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities(CyncLanFan(entry, dev, sub_id) for dev, sub_id in entities_of_kind(entry, "fan"))


class CyncLanFan(CyncLanEntity, FanEntity):
    _attr_supported_features = (
        FanEntityFeature.SET_SPEED | FanEntityFeature.PRESET_MODE | FanEntityFeature.TURN_ON | FanEntityFeature.TURN_OFF
    )

    def __init__(self, entry, device, sub_id):
        super().__init__(entry, device, sub_id)
        self._attr_preset_modes = [p for p in device.get("capabilities", {}).get("presets", []) if p != "off"]

    @property
    def is_on(self) -> bool | None:
        return self.cync_state.get("on")

    @property
    def percentage(self) -> int | None:
        if not self.cync_state.get("on"):
            return 0
        return self.cync_state.get("percentage")

    @property
    def preset_mode(self) -> str | None:
        preset = self.cync_state.get("preset")
        return preset if preset in (self._attr_preset_modes or []) else None

    async def async_set_percentage(self, percentage: int) -> None:
        if percentage == 0:
            await self._command("turn_off")
        else:
            await self._command("set_fan", percentage=percentage)

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        await self._command("set_fan", preset=preset_mode)

    async def async_turn_on(self, percentage: int | None = None, preset_mode: str | None = None, **kwargs: Any) -> None:
        if preset_mode is not None:
            await self.async_set_preset_mode(preset_mode)
        elif percentage is not None:
            await self.async_set_percentage(percentage)
        else:
            await self._command("turn_on")

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._command("turn_off")
