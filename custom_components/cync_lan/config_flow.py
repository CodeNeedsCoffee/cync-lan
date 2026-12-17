"""Config flow (host, port, token, then the first export if needed) and options flow (re-export devices)."""
from __future__ import annotations

import logging
from typing import Any, Mapping

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import (
    CONF_EMAIL,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_TOKEN,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .client import CyncLanAuthError, CyncLanClient, CyncLanCommandError, CyncLanError
from .const import DEFAULT_PORT, DOMAIN

_LOGGER = logging.getLogger(__name__)

CONF_CODE = "code"
# the export asks the Cync cloud about every device; give it time
EXPORT_TIMEOUT = 180.0

LOGIN_SCHEMA = vol.Schema({vol.Required(CONF_EMAIL): str, vol.Required(CONF_PASSWORD): str})
CODE_SCHEMA = vol.Schema({vol.Required(CONF_CODE): str})

# bridge error code -> form error key (strings.json)
_EXPORT_ERRORS = {
    "login_failed": "login_failed",
    "invalid": "invalid_code",
    "cloud_error": "cloud_error",
    "export_failed": "export_failed",
    "login_required": "login_failed",
}


class _CloudExportSteps:
    """Sign in to the Cync account through the bridge and export the devices. The email and password live only in
    this flow object between the two steps; they are never written to the config entry."""

    _email: str | None = None
    _password: str | None = None

    def _export_client(self) -> CyncLanClient:
        raise NotImplementedError

    async def _export_finished(self) -> ConfigFlowResult:
        raise NotImplementedError

    async def async_step_cloud_login(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                await self._export_client().request(
                    {"type": "export_request_code", "email": user_input[CONF_EMAIL]}
                )
            except CyncLanCommandError as err:
                errors["base"] = "code_not_sent" if err.code == "cloud_error" else _EXPORT_ERRORS.get(err.code, "unknown")
            except CyncLanError:
                errors["base"] = "cannot_connect"
            else:
                self._email, self._password = user_input[CONF_EMAIL].strip(), user_input[CONF_PASSWORD]
                return await self.async_step_cloud_code()
        schema = self.add_suggested_values_to_schema(LOGIN_SCHEMA, {CONF_EMAIL: (user_input or {}).get(CONF_EMAIL)})
        return self.async_show_form(step_id="cloud_login", data_schema=schema, errors=errors)

    async def async_step_cloud_code(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                await self._export_client().request(
                    {"type": "export_login", "email": self._email, "password": self._password,
                     "code": user_input[CONF_CODE].strip()},
                    timeout=EXPORT_TIMEOUT,
                )
            except CyncLanCommandError as err:
                errors["base"] = _EXPORT_ERRORS.get(err.code, "unknown")
            except CyncLanError:
                errors["base"] = "cannot_connect"
            else:
                self._password = None
                return await self._export_finished()
        return self.async_show_form(
            step_id="cloud_code", data_schema=CODE_SCHEMA, errors=errors,
            description_placeholders={"email": self._email or ""},
        )


class CyncLanConfigFlow(_CloudExportSteps, ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._client: CyncLanClient | None = None
        self._data: dict[str, Any] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return CyncLanOptionsFlow()

    async def _connect(self, host: str, port: int, token: str) -> tuple[dict[str, str], dict[str, Any] | None]:
        """Open a connection to the bridge and keep it for the following steps."""
        await self._close()
        client = CyncLanClient(async_get_clientsession(self.hass), host, port, token)
        try:
            snapshot = await client.connect()
        except CyncLanAuthError:
            await client.close()
            return {"base": "invalid_auth"}, None
        except CyncLanError:
            await client.close()
            return {"base": "cannot_connect"}, None
        self._client = client
        return {}, snapshot

    async def _close(self) -> None:
        if self._client is not None:
            await self._client.close()
            self._client = None

    def async_remove(self) -> None:
        """The flow was abandoned: drop the connection."""
        if self._client is not None:
            self.hass.async_create_task(self._close())

    def _export_client(self) -> CyncLanClient:
        if self._client is None:
            raise CyncLanError("not connected")
        return self._client

    async def _export_finished(self) -> ConfigFlowResult:
        # the bridge restarts to load the devices; setup retries until it is back
        await self._close()
        return self.async_create_entry(title=f"Cync LAN ({self._data[CONF_HOST]})", data=self._data)

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors, snapshot = await self._connect(user_input[CONF_HOST], user_input[CONF_PORT], user_input[CONF_TOKEN])
            if not errors:
                bridge = (snapshot or {}).get("bridge", {})
                bridge_id = bridge.get("id") or f"{user_input[CONF_HOST]}:{user_input[CONF_PORT]}"
                await self.async_set_unique_id(bridge_id)
                self._abort_if_unique_id_configured(
                    updates={CONF_HOST: user_input[CONF_HOST], CONF_PORT: user_input[CONF_PORT]}
                )
                self._data = dict(user_input)
                if bridge.get("has_config") is False:
                    if bridge.get("can_export"):
                        return await self.async_step_cloud_login()
                    await self._close()
                    return self.async_abort(reason="no_devices")
                await self._close()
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
            errors, _ = await self._connect(entry.data[CONF_HOST], entry.data[CONF_PORT], user_input[CONF_TOKEN])
            await self._close()
            if not errors:
                return self.async_update_reload_and_abort(entry, data_updates={CONF_TOKEN: user_input[CONF_TOKEN]})
        return self.async_show_form(
            step_id="reauth_confirm", data_schema=vol.Schema({vol.Required(CONF_TOKEN): str}), errors=errors
        )


class CyncLanOptionsFlow(_CloudExportSteps, OptionsFlow):
    """Configure → re-export the devices from the Cync account (after adding or renaming devices in the app)."""

    def _export_client(self) -> CyncLanClient:
        return self.config_entry.runtime_data.client

    async def _export_finished(self) -> ConfigFlowResult:
        # the bridge restarts; the integration reconnects and reloads when it sees new devices
        return self.async_create_entry(data={})

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        try:
            status = await self._export_client().request({"type": "export_status"})
        except CyncLanCommandError as err:
            if err.code == "not_supported":
                return self.async_abort(reason="export_not_supported")
            return self.async_abort(reason="cannot_connect")
        except CyncLanError:
            return self.async_abort(reason="cannot_connect")
        if status.get("logged_in"):
            return self.async_show_menu(step_id="init", menu_options=["reexport", "cloud_login"])
        return await self.async_step_cloud_login()

    async def async_step_reexport(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                await self._export_client().request({"type": "export_run"}, timeout=EXPORT_TIMEOUT)
            except CyncLanCommandError as err:
                if err.code == "login_required":
                    return await self.async_step_cloud_login()
                errors["base"] = _EXPORT_ERRORS.get(err.code, "unknown")
            except CyncLanError:
                errors["base"] = "cannot_connect"
            else:
                return await self._export_finished()
        return self.async_show_form(step_id="reexport", data_schema=vol.Schema({}), errors=errors)
