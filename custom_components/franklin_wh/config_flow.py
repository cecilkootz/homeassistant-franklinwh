"""Config flow for FranklinWH integration."""
from __future__ import annotations

import logging
from typing import Any

import httpx

from . import franklinwh as franklinwh_lib
from .franklinwh.client import (
    AccountLockedException,
    ApiUnavailableException,
    DeviceTimeoutException,
    GatewayOfflineException,
    InvalidCredentialsException,
    TokenExpiredException,
)
from homeassistant.helpers.httpx_client import get_async_client
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.exceptions import HomeAssistantError
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .const import (
    CONF_CONNECTION,
    CONF_GATEWAY_ID,
    CONF_HOST,
    CONF_MODBUS,
    CONF_SCAN_INTERVAL,
    CONNECTION_CLOUD,
    CONNECTION_LOCAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)
from .coordinator import AUTH_STATE_KEY
from .franklinwh.local import DirectConnectClient, LocalError, SunSpecClient

_LOGGER = logging.getLogger(__name__)


async def validate_input(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any]:
    """Validate the user input allows us to connect.

    Data has the keys from STEP_USER_DATA_SCHEMA with values provided by the user.
    """
    username = data[CONF_USERNAME]
    password = data[CONF_PASSWORD]
    gateway_id = data[CONF_GATEWAY_ID]

    try:
        http_session = get_async_client(hass)
        token_fetcher = franklinwh_lib.TokenFetcher(username, password, session=http_session)
        client = franklinwh_lib.Client(token_fetcher, gateway_id, session=http_session)

        # Validate by fetching stats (async, no executor needed)
        stats = await client.get_stats()

        if stats is None:
            raise CannotConnect("Unable to fetch data from FranklinWH")

        return {
            "title": f"FranklinWH {gateway_id[-6:]}",
            "gateway_id": gateway_id,
        }
    except InvalidCredentialsException as err:
        raise InvalidAuth from err
    except AccountLockedException as err:
        raise AccountLocked from err
    except GatewayOfflineException as err:
        raise InvalidGateway from err
    except DeviceTimeoutException as err:
        _LOGGER.error("Device timeout - gateway may be offline or unreachable")
        raise CannotConnect(
            "Gateway device timed out. Please verify:\n"
            "1. Gateway is powered on and connected to network\n"
            "2. Gateway ID is correct\n"
            "3. FranklinWH cloud services are online"
        ) from err
    except (ApiUnavailableException, TokenExpiredException, httpx.HTTPError) as err:
        # The cloud is having a bad moment; say so instead of blaming the
        # credentials and sending the user off to reset a working password.
        _LOGGER.error("FranklinWH cloud is unreachable or erroring: %s", err)
        raise CannotConnect from err
    except Exception as err:
        _LOGGER.exception("Unexpected exception: %s", err)
        raise CannotConnect from err


class FranklinWHConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for FranklinWH."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # Check if already configured
            await self.async_set_unique_id(user_input[CONF_GATEWAY_ID])
            self._abort_if_unique_id_configured()

            try:
                info = await validate_input(self.hass, user_input)
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except AccountLocked:
                errors["base"] = "account_locked"
            except InvalidGateway:
                errors["base"] = "invalid_gateway"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"
            else:
                return self.async_create_entry(title=info["title"], data=user_input)

        data_schema = vol.Schema(
            {
                vol.Required(CONF_USERNAME): cv.string,
                vol.Required(CONF_PASSWORD): cv.string,
                vol.Required(CONF_GATEWAY_ID): cv.string,
            }
        )

        return self.async_show_form(
            step_id="user", data_schema=data_schema, errors=errors
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> FlowResult:
        """Handle reauth when credentials are invalid."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle reauth confirmation."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # Get the existing entry
            entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
            if entry is None:
                return self.async_abort(reason="reauth_failed")

            # Combine existing data with new credentials
            data = {**entry.data, **user_input}

            try:
                await validate_input(self.hass, data)
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except AccountLocked:
                errors["base"] = "account_locked"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"
            else:
                # Start the failure grace period over so a flaky cloud doesn't
                # immediately re-prompt with the credentials just confirmed good.
                self.hass.data.get(AUTH_STATE_KEY, {}).pop(entry.entry_id, None)
                self.hass.config_entries.async_update_entry(entry, data=data)
                await self.hass.config_entries.async_reload(entry.entry_id)
                return self.async_abort(reason="reauth_successful")

        data_schema = vol.Schema(
            {
                vol.Required(CONF_USERNAME): cv.string,
                vol.Required(CONF_PASSWORD): cv.string,
            }
        )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=data_schema,
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> FranklinWHOptionsFlow:
        """Get the options flow for this handler."""
        return FranklinWHOptionsFlow()


async def validate_local(gateway_id: str, host: str, modbus: bool) -> str | None:
    """Check the aGate answers locally; return an error key, or None."""
    try:
        await DirectConnectClient(host, gateway_id).identify()
    except LocalError as err:
        _LOGGER.warning("Direct Connect check failed for %s: %s", host, err)
        return "local_wrong_gateway" if "is not gateway" in str(err) else "local_cannot_connect"
    if modbus:
        try:
            await SunSpecClient(host).snapshot()
        except LocalError as err:
            _LOGGER.warning("Modbus check failed for %s: %s", host, err)
            return "modbus_cannot_connect"
    return None


class FranklinWHOptionsFlow(config_entries.OptionsFlow):
    """Handle options flow for FranklinWH."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manage the options."""
        errors: dict[str, str] = {}
        options = {**self.config_entry.options, **(user_input or {})}

        if user_input is not None:
            if user_input[CONF_CONNECTION] == CONNECTION_LOCAL:
                host = (user_input.get(CONF_HOST) or "").strip()
                if not host:
                    errors[CONF_HOST] = "host_required"
                elif error := await validate_local(
                    self.config_entry.data[CONF_GATEWAY_ID],
                    host,
                    user_input.get(CONF_MODBUS, True),
                ):
                    errors["base"] = error
                else:
                    user_input[CONF_HOST] = host
            if not errors:
                return self.async_create_entry(title="", data=user_input)

        data_schema = vol.Schema(
            {
                vol.Required(
                    CONF_CONNECTION,
                    default=options.get(CONF_CONNECTION, CONNECTION_CLOUD),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[CONNECTION_CLOUD, CONNECTION_LOCAL],
                        translation_key=CONF_CONNECTION,
                        mode=SelectSelectorMode.LIST,
                    )
                ),
                vol.Optional(
                    CONF_HOST, description={"suggested_value": options.get(CONF_HOST)}
                ): cv.string,
                vol.Optional(CONF_MODBUS, default=options.get(CONF_MODBUS, True)): bool,
                vol.Optional(
                    CONF_SCAN_INTERVAL,
                    default=options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
                ): vol.All(vol.Coerce(int), vol.Range(min=30, max=3600)),
            }
        )

        return self.async_show_form(step_id="init", data_schema=data_schema, errors=errors)


class CannotConnect(HomeAssistantError):
    """Error to indicate we cannot connect."""


class InvalidAuth(HomeAssistantError):
    """Error to indicate there is invalid auth."""


class AccountLocked(HomeAssistantError):
    """Error to indicate the FranklinWH account is temporarily locked."""


class InvalidGateway(HomeAssistantError):
    """Error to indicate the gateway ID is invalid."""
