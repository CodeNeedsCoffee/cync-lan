"""Cync plugs and on/off switches."""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import CyncLanConfigEntry
from .entity import CyncLanEntity, entities_of_kind


async def async_setup_entry(
    hass: HomeAssistant, entry: CyncLanConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities(CyncLanSwitch(entry, dev, sub_id) for dev, sub_id in entities_of_kind(entry, "switch"))


class CyncLanSwitch(CyncLanEntity, SwitchEntity):
    @property
    def is_on(self) -> bool | None:
        return self.cync_state.get("on")

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._command("turn_on")

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._command("turn_off")
