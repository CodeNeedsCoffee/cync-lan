"""Config flow: host, port and API token of a cync-lan bridge."""
from __future__ import annotations

from typing import Any, Mapping

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .client import CyncLanAuthError, CyncLanClient, CyncLanError
from .const import DEFAULT_PORT, DOMAIN


class CyncLanConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def _probe(self, host: str, port: int, token: str) -> tuple[dict[str, str], dict[str, Any] | None]:
        client = CyncLanClient(async_get_clientsession(self.hass), host, port, token)
        try:
            snapshot = await client.connect()
        except CyncLanAuthError:
            return {"base": "invalid_auth"}, None
        except CyncLanError:
            return {"base": "cannot_connect"}, None
        finally:
            await client.close()
        return {}, snapshot

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors, snapshot = await self._probe(user_input[CONF_HOST], user_input[CONF_PORT], user_input[CONF_TOKEN])
            if not errors:
                bridge_id = (snapshot or {}).get("bridge", {}).get("id") or f"{user_input[CONF_HOST]}:{user_input[CONF_PORT]}"
                await self.async_set_unique_id(bridge_id)
                self._abort_if_unique_id_configured(updates={CONF_HOST: user_input[CONF_HOST], CONF_PORT: user_input[CONF_PORT]})
                return self.async_create_entry(title=f"Cync LAN ({user_input[CONF_HOST]})", data=user_input)
        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=(user_input or {}).get(CONF_HOST, "")): str,
                vol.Required(CONF_PORT, default=(user_input or {}).get(CONF_PORT, DEFAULT_PORT)): vol.All(
                    vol.Coerce(int), vol.Range(min=1, max=65535)
                ),
                vol.Required(CONF_TOKEN): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            errors, _ = await self._probe(entry.data[CONF_HOST], entry.data[CONF_PORT], user_input[CONF_TOKEN])
            if not errors:
                return self.async_update_reload_and_abort(entry, data_updates={CONF_TOKEN: user_input[CONF_TOKEN]})
        return self.async_show_form(
            step_id="reauth_confirm", data_schema=vol.Schema({vol.Required(CONF_TOKEN): str}), errors=errors
        )
