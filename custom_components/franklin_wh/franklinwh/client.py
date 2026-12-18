"""Client for interacting with FranklinWH gateway API.

This module provides classes and functions to authenticate, send commands,
and retrieve statistics from FranklinWH energy gateway devices.
"""

from __future__ import annotations
from collections.abc import Callable

import asyncio
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import json
import logging
import time
import zlib

import httpx

from .api import DEFAULT_URL_BASE

# Cloud calls that relay commands to the gateway (e.g. updateTouMode) routinely
# take longer than httpx's 5s default read timeout.
CLOUD_TIMEOUT = httpx.Timeout(30.0, connect=10.0)

LOGIN_TIMEOUT = httpx.Timeout(20.0, connect=10.0)
LOGIN_ATTEMPTS = 3
LOGIN_RETRY_DELAYS = (2.0, 5.0)
# A failed login is replayed to callers for this long instead of being retried.
# Without it, one bad token turns every request in a poll cycle into its own
# login burst, which the cloud answers with a rate limit or an account lock.
LOGIN_FAILURE_COOLDOWN = 30.0
# Rejected credentials get a much longer cooldown: retrying them once a minute
# is what trips the account lockout that then blocks the real fix.
CREDENTIAL_COOLDOWN = 300.0


class AccessoryType(Enum):
    """Represents the type of accessory connected to the FranklinWH gateway.

    Attributes:
        SMART_CIRCUIT_MODULE (int): A Smart Circuit module, see https://www.franklinwh.com/document/download/smart-circuits-module-installation-guide-sku-accy-scv2-us
        GENERATOR_MODULE (int): A Generator module, see https://www.franklinwh.com/document/download/generator-module-installation-guide-sku-accy-genv2-us
    """

    GENERATOR_MODULE = 3
    SMART_CIRCUIT_MODULE = 4


def to_hex(inp):
    """Convert an integer to an 8-character uppercase hexadecimal string.

    Parameters
    ----------
    inp : int
        The integer to convert.

    Returns:
    -------
    str
        The hexadecimal string representation of the input.
    """
    return f"{inp:08X}"


def empty_stats():
    """Return a Stats object with all values set to zero.

    Returns:
    -------
    Stats
        A Stats object with zeroed Current and Totals values.
    """
    return Stats(
        Current(
            0.0,
            0.0,
            False,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            GridStatus.NORMAL,
            None,
            {},
            None,
        ),
        Totals(
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
        ),
    )


class GridStatus(Enum):
    """Represents the status of the grid connection for the FranklinWH gateway.

    Attributes:
        NORMAL (int): Grid connection is normal / up.
        DOWN (int): Grid connection is abnormal / down.
        OFF (int): Grid connection is turned off at the gateway.

    OFF is set by software, specifically Settings / Go Off-Grid in the app.
    DOWN is external to the gateway.
    NORMAL indicates normal operation.
    """

    NORMAL = 0
    DOWN = 1
    OFF = 2

    @staticmethod
    def from_offgridreason(value: int | None) -> GridStatus:
        """Convert an offgridreason value to a GridStatus.

        Parameters
        ----------
        value : int | None
            The offgridreason value to convert.

        Returns:
        -------
        GridStatus
            The corresponding GridStatus.
        """
        match value:
            case None | -1:
                return GridStatus.NORMAL
            case 0:
                return GridStatus.DOWN
            case 1:
                return GridStatus.OFF
            case _:
                raise ValueError(f"Unknown offgridreason value: {value}")


@dataclass
class Current:
    """Current statistics for FranklinWH gateway."""

    solar_production: float
    generator_production: float
    generator_enabled: bool
    battery_use: float
    grid_use: float
    home_load: float
    battery_soc: float
    switch_1_load: float
    switch_2_load: float
    v2l_use: float
    grid_status: GridStatus
    mode_name: str | None
    apower_power_by_sn: dict[str, float]
    # The profile id the gateway is running, or an override code such as
    # STORM_HEDGE_MODE_ID. Some polls omit it.
    running_mode_id: int | None = None
    apower_soc_by_sn: dict[str, float] | None = None


@dataclass
class Totals:
    """Total energy statistics for FranklinWH gateway."""

    battery_charge: float
    battery_discharge: float
    grid_import: float
    grid_export: float
    solar: float
    generator: float
    home_use: float
    switch_1_use: float
    switch_2_use: float
    v2l_export: float
    v2l_import: float
    solar_to_home: float
    grid_to_home: float
    battery_to_home: float
    generator_to_home: float
    grid_to_battery: float
    solar_to_battery: float
    solar_to_grid: float
    battery_to_grid: float
    ambient_temperature: float


@dataclass
class Stats:
    """Statistics for FranklinWH gateway."""

    current: Current
    totals: Totals


@dataclass
class ModeStatus:
    """Current selected mode and reserve settings as shown in the app."""

    mode_key: str | None
    mode_name: str | None
    current_mode_id: int | None
    time_of_use_reserve: int | None
    self_consumption_reserve: int | None
    emergency_backup_reserve: int | None
    storm_hedge_enabled: bool | None = None
    tou_send_status: int | None = None
    stop_mode: int | None = None
    # Profile ids are per site, so the running mode id is resolved through these.
    profiles: dict[int, str] = field(default_factory=dict)

    @property
    def current_reserve(self) -> int | None:
        """Return reserve for the currently selected mode."""
        if self.mode_key == MODE_TIME_OF_USE:
            return self.time_of_use_reserve
        if self.mode_key == MODE_SELF_CONSUMPTION:
            return self.self_consumption_reserve
        if self.mode_key == MODE_EMERGENCY_BACKUP:
            return self.emergency_backup_reserve
        return None


@dataclass
class SystemOverview:
    """System-wide summary values shown in app settings/system pages."""

    apower_count: int | None
    total_storage_capacity: float | None


@dataclass
class BenefitInfo:
    """Daily benefit and savings information."""

    savings_today: float | None
    currency: str | None


@dataclass
class ChargePowerDetails:
    """Estimated backup runtime details."""

    estimated_backup_minutes: int | None
    estimated_backup_text: str | None


@dataclass
class StormEvent:
    """A storm Storm Hedge is preparing for or responding to."""

    id: int | None
    severity: str | None
    onset: str | None  # gateway local time, "YYYY-MM-DD HH:MM:SS"
    duration_minutes: int | None


@dataclass
class ApowerInfo:
    """Information about an individual aPower battery unit in the cluster."""

    apower_sn: str
    rated_power: float  # kW
    rated_capacity: float  # kWh
    status: int
    remaining_power: float  # kWh
    soc: float  # %
    current_power: float | None = None  # kW (negative = charging, positive = discharging)


MODE_TIME_OF_USE = "time_of_use"
MODE_SELF_CONSUMPTION = "self_consumption"
MODE_EMERGENCY_BACKUP = "emergency_backup"
MODE_SMART_ENERGY_DISPATCH = "smart_energy_dispatch"
MODE_STORM_HEDGE = "storm_hedge"

# Reported as the running mode while Storm Hedge holds the battery in backup.
STORM_HEDGE_MODE_ID = 6

# Accepted, or queued until an offline gateway reconnects.
COMMAND_ACCEPTED_CODES = (200, 176)

MODE_MAP = {
    9322: MODE_TIME_OF_USE,
    9323: MODE_SELF_CONSUMPTION,
    9324: MODE_EMERGENCY_BACKUP,
}

WORK_MODE_MAP = {
    1: MODE_TIME_OF_USE,
    2: MODE_SELF_CONSUMPTION,
    3: MODE_EMERGENCY_BACKUP,
    7: MODE_SMART_ENERGY_DISPATCH,
}

MODE_LABELS = {
    MODE_TIME_OF_USE: "Time of Use (TOU)",
    MODE_SELF_CONSUMPTION: "Self-Consumption",
    MODE_EMERGENCY_BACKUP: "Emergency Backup",
    MODE_SMART_ENERGY_DISPATCH: "Energy Optimizer",
}


class Mode:
    """A requested operating mode and its reserve.

    Profile ids are per site, so set_mode() resolves them from the gateway.
    """

    @staticmethod
    def time_of_use(soc: int):
        """Create a time of use mode instance."""
        return Mode(soc, work_mode=1, old_index=3)

    @staticmethod
    def emergency_backup(soc: int):
        """Create an emergency backup mode instance."""
        return Mode(soc, work_mode=3, old_index=1)

    @staticmethod
    def self_consumption(soc: int):
        """Create a self consumption mode instance."""
        return Mode(soc, work_mode=2, old_index=2)

    def __init__(self, soc: int, work_mode: int, old_index: int) -> None:
        """Initialize a Mode instance."""
        self.soc = soc
        self.workMode = work_mode
        # Fallback only: the app sends the profile's own oldIndex.
        self.oldIndex = old_index


class SwitchState(tuple[bool | None, bool | None, bool | None]):
    """Represents the state of the smart switches connected to the FranklinWH gateway.

    Each element in the tuple corresponds to a switch:
        - True: Switch is ON
        - False: Switch is OFF
        - None: Switch state is unchanged
    """

    __slots__ = ()

    def __new__(cls, lst: list[bool | None] | None = None):
        """Convert a list to a SwitchState tuple.

        Parameters
        ----------
        lst : optional list[bool | None]
            The list to convert, defaults to [None, None, None].

        Returns:
        -------
        SwitchState
            The converted SwitchState tuple.
        """
        if lst is None:
            lst = [None, None, None]

        if len(lst) != 3:
            raise ValueError(
                "List must have exactly 3 elements to convert to SwitchState."
            )
        return super().__new__(cls, lst)


class TokenExpiredException(Exception):
    """raised when the token has expired to signal upstream that you need to create a new client or inject a new token."""


class AccountLockedException(Exception):
    """raised when the account is locked."""


class InvalidCredentialsException(Exception):
    """raised when the credentials are invalid."""


class DeviceTimeoutException(Exception):
    """raised when the device times out."""


class GatewayOfflineException(Exception):
    """raised when the gateway is offline."""


class CommandRejectedException(Exception):
    """raised when the cloud refuses a command or reports it did not take."""


class ApiUnavailableException(Exception):
    """raised when the cloud returns a response we can't use (5xx, HTML error page, unexpected shape).

    Always transient: it says nothing about whether the credentials are good.
    """


class AuthServiceUnavailableException(ApiUnavailableException):
    """raised when the login endpoint itself fails.

    Distinct from InvalidCredentialsException: the credentials were never judged,
    so this must not lead to a reauth prompt.
    """


class HttpClientFactory:
    """Factory to create AsyncClient."""

    @staticmethod
    def default_get_client() -> httpx.AsyncClient:
        """Create an HTTP/2 AsyncClient."""
        return httpx.AsyncClient(http2=True)

    factory: Callable[..., httpx.AsyncClient] = default_get_client

    @classmethod
    def set_client_factory(cls, factory: Callable[..., httpx.AsyncClient]) -> None:
        """Set AsyncClient factory method."""
        cls.factory = factory

    @classmethod
    def get_client(cls) -> httpx.AsyncClient:
        """Create an AsyncClient via factory method."""
        return cls.factory()


class TokenFetcher(HttpClientFactory):
    """Fetches and refreshes authentication tokens for FranklinWH API."""

    def __init__(self, username: str, password: str, session: httpx.AsyncClient | None = None) -> None:
        """Initialize the TokenFetcher with the provided username and password."""
        self.username = username
        self.password = password
        self.info: dict | None = None
        self._session = session
        self._token: str | None = None
        self._lock = asyncio.Lock()
        self._last_failure: Exception | None = None
        self._last_failure_at = 0.0
        self.logger = logging.getLogger("franklinwh")

    async def get_token(self, stale_token: str | None = None) -> str:
        """Return a usable token, logging in only when one is actually needed.

        `stale_token` is the token the caller just had rejected. If another task
        has already replaced it, the replacement is handed back instead of
        logging in again, so a single expired token doesn't turn a poll cycle's
        parallel requests into a burst of logins.
        """
        async with self._lock:
            if self._token is not None and self._token != stale_token:
                return self._token
            return await self._login()

    async def _login(self) -> str:
        """Log in, retrying transient failures and caching the outcome."""
        now = time.monotonic()
        if self._last_failure is not None:
            cooldown = (
                CREDENTIAL_COOLDOWN
                if isinstance(
                    self._last_failure,
                    (InvalidCredentialsException, AccountLockedException),
                )
                else LOGIN_FAILURE_COOLDOWN
            )
            if now - self._last_failure_at < cooldown:
                # Raise a copy: re-raising the stored instance on every poll
                # would keep appending frames to its traceback.
                raise type(self._last_failure)(*self._last_failure.args)

        try:
            for attempt in range(LOGIN_ATTEMPTS):
                try:
                    self.info = await self.fetch_token()
                    break
                except (InvalidCredentialsException, AccountLockedException):
                    raise
                except Exception as err:
                    if attempt == LOGIN_ATTEMPTS - 1:
                        raise AuthServiceUnavailableException(
                            f"Login failed after {LOGIN_ATTEMPTS} attempts: {err!r}"
                        ) from err
                    delay = LOGIN_RETRY_DELAYS[
                        min(attempt, len(LOGIN_RETRY_DELAYS) - 1)
                    ]
                    self.logger.debug(
                        "Login attempt %d/%d failed (%s); retrying in %.1fs",
                        attempt + 1,
                        LOGIN_ATTEMPTS,
                        err,
                        delay,
                    )
                    await asyncio.sleep(delay)
        except Exception as err:
            self._last_failure = err
            self._last_failure_at = time.monotonic()
            raise

        self._last_failure = None
        self._token = self.info["token"]
        return self._token

    @staticmethod
    async def login(username: str, password: str):
        """Log in to the FranklinWH API and retrieve an authentication token."""
        await TokenFetcher(username, password).get_token()

    async def fetch_token(self) -> dict:
        """Log in to the FranklinWH API and retrieve account information."""
        url = (
            DEFAULT_URL_BASE + "hes-gateway/terminal/initialize/appUserOrInstallerLogin"
        )
        form = {
            "account": self.username,
            "password": hashlib.md5(bytes(self.password, "ascii")).hexdigest(),
            "lang": "en_US",
            "type": 1,
        }
        if self._session is not None:
            res = await self._session.post(url, data=form, timeout=LOGIN_TIMEOUT)
        else:
            async with self.get_client() as client:
                res = await client.post(url, data=form, timeout=LOGIN_TIMEOUT)
        res.raise_for_status()
        try:
            js = res.json()
        except ValueError as err:
            raise ApiUnavailableException(
                f"Login returned a non-JSON response (HTTP {res.status_code})"
            ) from err

        code = js.get("code")
        if code == 401:
            raise InvalidCredentialsException(js.get("message") or "Invalid credentials")

        if code == 400:
            raise AccountLockedException(js.get("message") or "Account locked")

        result = js.get("result")
        if not isinstance(result, dict) or not result.get("token"):
            # A missing token means the cloud is misbehaving, not that the
            # credentials are wrong; keep it out of the reauth path.
            raise ApiUnavailableException(
                f"Login response contained no token (code {code}: {js.get('message')})"
            )

        return result


class Client(HttpClientFactory):
    """Client for interacting with FranklinWH gateway API."""

    def __init__(
        self, fetcher: TokenFetcher, gateway: str, url_base: str = DEFAULT_URL_BASE, session: httpx.AsyncClient | None = None
    ) -> None:
        """Initialize the Client with the provided TokenFetcher, gateway ID, and optional URL base."""
        self.fetcher = fetcher
        self.gateway = gateway
        self.url_base = url_base
        self.token = ""
        self.snno = 0
        self.session = session if session is not None else self.get_client()

        # to enable detailed logging add this to configuration.yaml:
        # logger:
        #   logs:
        #     franklinwh: debug

        self.logger = logging.getLogger("franklinwh")
        self.logger.debug("Session class: %s", type(self.session))
        if self.logger.isEnabledFor(logging.DEBUG):

            async def debug_request(request: httpx.Request):
                body = request.content
                if body and request.headers.get("Content-Type", "").startswith(
                    "application/json"
                ):
                    body = json.dumps(json.loads(body), ensure_ascii=False)
                self.logger.debug(
                    "Request: %s %s %s %s",
                    request.method,
                    request.url,
                    request.headers,
                    body,
                )
                return request

            async def debug_response(response: httpx.Response):
                await response.aread()
                self.logger.debug(
                    "Response: %s %s %s %s",
                    response.status_code,
                    response.url,
                    response.headers,
                    response.json(),
                )
                return response

            self.session.event_hooks["request"].append(debug_request)
            self.session.event_hooks["response"].append(debug_response)

    async def _post(self, url, payload, params: dict | None = None):
        self.logger.debug("[cloud] POST %s", url)
        if params is not None:
            params = params.copy()
            params.update({"gatewayId": self.gateway, "lang": "en_US"})

        async def __post():
            return self._json(
                await self.session.post(
                    url,
                    params=params,
                    headers={
                        "loginToken": self.token,
                        "Content-Type": "application/json",
                    },
                    data=payload,
                    timeout=CLOUD_TIMEOUT,
                )
            )

        return await self._send(__post)

    async def _post_form(self, url, payload):
        self.logger.debug("[cloud] POST (form) %s", url)
        async def __post():
            return self._json(
                await self.session.post(
                    url,
                    headers={
                        "loginToken": self.token,
                        "Content-Type": "application/x-www-form-urlencoded",
                        "optsource": "3",
                    },
                    data=payload,
                    timeout=CLOUD_TIMEOUT,
                )
            )

        return await self._send(__post)

    async def _get(self, url, params: dict | None = None):
        self.logger.debug("[cloud] GET %s", url)
        if params is None:
            params = {}
        else:
            params = params.copy()
        params.update({"gatewayId": self.gateway, "lang": "en_US"})

        async def __get():
            return self._json(
                await self.session.get(
                    url,
                    params=params,
                    headers={"loginToken": self.token},
                    timeout=CLOUD_TIMEOUT,
                )
            )

        return await self._send(__get)

    @staticmethod
    def _json(res: httpx.Response) -> dict:
        """Parse an API response, treating undecodable bodies as a cloud outage."""
        try:
            js = res.json()
        except ValueError as err:
            raise ApiUnavailableException(
                f"Cloud API returned a non-JSON response (HTTP {res.status_code})"
            ) from err
        if not isinstance(js, dict):
            raise ApiUnavailableException(
                f"Cloud API returned an unexpected response (HTTP {res.status_code})"
            )
        return js

    async def _send(self, do_request):
        """Run a request, refreshing the token once if the cloud rejects it."""
        used_token = self.token
        res = await do_request()
        if res.get("code") != 401:
            return res

        await self.refresh_token(stale_token=used_token)
        res = await do_request()
        if res.get("code") == 401:
            # A freshly issued token was rejected, so this is the cloud
            # misbehaving rather than a credential problem.
            raise TokenExpiredException(
                res.get("message") or "Token rejected immediately after refresh"
            )
        return res

    async def refresh_token(self, stale_token: str | None = None):
        """Refresh the authentication token using the TokenFetcher."""
        self.token = await self.fetcher.get_token(stale_token)

    async def get_accessories(self):
        """Get the list of accessories connected to the gateway."""
        url = self.url_base + "hes-gateway/common/getAccessoryList"
        # with no accessories this returns:
        # {"code":200,"message":"Query success!","result":[],"success":true,"total":0}
        return (await self._get(url))["result"]

    async def get_smart_switch_state(self) -> SwitchState:
        """Get the current state of the smart switches."""
        # TODO(richo) This API is super in flux, both because of how vague the
        # underlying API is and also trying to figure out what to do with
        # inconsistency.
        # Whether this should use the _switch_status() API is super unclear.
        # Maybe I will reach out to FranklinWH once I have published.
        status = await self._status()
        switches = [x == 1 for x in status["pro_load"]]
        return SwitchState(switches)

    async def set_smart_switch_state(self, state: SwitchState):
        """Set the state of the smart circuits.

        Setting a value in the state tuple to True will turn on that circuit,
        setting to False will turn it off. Setting to None will make it
        unchanged.
        """

        payload = await self._switch_status()
        payload["opt"] = 1
        payload.pop("modeChoose")
        payload.pop("result")

        if payload["SwMerge"] == 1:
            if state[0] != state[1]:
                raise RuntimeError(
                    "Smart switches 1 and 2 are merged! Setting them to different values could do bad things to your house. Aborting."
                )

        def set_value(keys, value):
            for k in keys:
                payload[k] = value

        for i in range(3):
            sw = i + 1
            if state[i] is not None:
                mode = f"Sw{sw}Mode"
                msg_type = f"Sw{sw}MsgType"
                pro_load = f"Sw{sw}ProLoad"

                payload[msg_type] = 1
                payload[mode] = int(bool(state[i]))
                payload[pro_load] = payload[mode] ^ 1

        wire_payload = self._build_payload(311, payload)
        data = (await self._mqtt_send(wire_payload))["result"]["dataArea"]
        return json.loads(data)

    # Sends a 203 which is a high level status
    async def _status(self):
        payload = self._build_payload(203, {"opt": 1, "refreshData": 1})
        data = (await self._mqtt_send(payload))["result"]["dataArea"]
        return json.loads(data)

    # Sends a 311 which appears to be a more specific switch command
    async def _switch_status(self):
        payload = self._build_payload(311, {"opt": 0, "order": self.gateway})
        data = (await self._mqtt_send(payload))["result"]["dataArea"]
        return json.loads(data)

    # Sends a 353 which grabs real-time smart-circuit load information
    # https://github.com/richo/homeassistant-franklinwh/issues/27#issuecomment-2714422732
    async def _switch_usage(self):
        payload = self._build_payload(353, {"opt": 0, "order": self.gateway})
        data = (await self._mqtt_send(payload))["result"]["dataArea"]
        return json.loads(data)

    @staticmethod
    def _check_command(res: dict, action: str) -> int:
        """Raise unless the cloud accepted a command."""
        code = res.get("code")
        if code not in COMMAND_ACCEPTED_CODES:
            raise CommandRejectedException(f"{action} rejected ({code}): {res.get('message')}")
        return code

    def _select_profile(self, tou_data: dict, work_mode: int) -> dict | None:
        """Pick the profile a mode switch should target.

        A site can have several profiles with the same workMode (e.g. a tariff
        plus "Default"); prefer the active one, then any not named Default.
        """
        candidates = [
            item
            for item in tou_data.get("list") or []
            if isinstance(item, dict) and self._to_int(item.get("workMode")) == work_mode
        ]
        if not candidates:
            return None
        active_id = self._to_int(tou_data.get("currendId"))
        for item in candidates:
            if self._to_int(item.get("id")) == active_id:
                return item
        for item in candidates:
            if str(item.get("name", "")).strip().lower() != "default":
                return item
        return candidates[0]

    async def _storm_hedge_flag(self, tou_data: dict) -> int:
        """Return the user's Storm Hedge setting, which updateTouMode overwrites."""
        value = self._to_int(tou_data.get("stromEn"))
        if value is None:
            settings = await self.get_storm_settings()
            value = self._to_int(settings.get("enableStorm"))
        if value is None:
            raise CommandRejectedException(
                "Storm Hedge setting is unknown; refusing to overwrite it"
            )
        return value

    async def set_mode(self, mode):
        """Set the operating mode, sending the parameters the app sends."""
        tou_data = await self.get_gateway_tou_list()
        profile = self._select_profile(tou_data, mode.workMode)
        if profile is None:
            raise CommandRejectedException(
                f"Gateway has no profile for workMode {mode.workMode}"
            )
        old_index = self._to_int(profile.get("oldIndex"))
        params = {
            "currendId": self._to_int(profile.get("id")),
            "workMode": mode.workMode,
            "oldIndex": old_index if old_index is not None else mode.oldIndex,
            "electricityType": self._to_int(profile.get("electricityType")) or 1,
        }
        if mode.workMode == 3:
            # Until changed; nextWorkMode only applies to timed backups.
            params.update({"backupForeverFlag": 1, "nextWorkMode": 2})
        else:
            params.update(
                {"soc": mode.soc, "stromEn": await self._storm_hedge_flag(tou_data)}
            )

        url = self.url_base + "hes-gateway/terminal/tou/updateTouModeV2"
        res = await self._post(url, None, params)
        if self._check_command(res, "updateTouModeV2") == 176:
            self.logger.warning("Mode change queued until the gateway reconnects")

    async def set_reserve(self, work_mode: int, soc: int) -> None:
        """Set a mode's backup reserve without switching to that mode."""
        tou_data = await self.get_gateway_tou_list()
        profile = self._select_profile(tou_data, work_mode)
        if profile is None:
            raise CommandRejectedException(f"Gateway has no profile for workMode {work_mode}")
        if profile.get("editSocFlag") is False:
            raise CommandRejectedException(
                f"The reserve for workMode {work_mode} is not adjustable on this gateway"
            )
        min_soc = self._to_int(profile.get("minSoc"))
        max_soc = self._to_int(profile.get("maxSoc"))
        if (min_soc is not None and soc < min_soc) or (max_soc is not None and soc > max_soc):
            raise ValueError(f"Reserve must be between {min_soc}% and {max_soc}%")

        params = {
            "workMode": work_mode,
            "electricityType": self._to_int(profile.get("electricityType")) or 1,
            "soc": soc,
        }
        url = self.url_base + "hes-gateway/terminal/tou/updateSocV2"
        self._check_command(await self._post(url, None, params), "updateSocV2")

    async def get_running_mode_id(self) -> int | None:
        """Return the profile id or override code the gateway reports it is running."""
        return self._to_int((await self._status()).get("mode"))

    async def get_storm_settings(self) -> dict:
        """Get Storm Hedge settings (enableStorm, advanceBackupTime, ...)."""
        url = self.url_base + "hes-gateway/terminal/weather/getStormSetting"
        return (await self._get(url, {"equipNo": self.gateway})).get("result") or {}

    async def set_storm_hedge(self, enabled: bool) -> None:
        """Turn Storm Hedge on or off."""
        url = self.url_base + "hes-gateway/terminal/weather/switchStorm"
        payload = json.dumps({"equipNo": self.gateway, "stormEn": int(enabled)})
        self._check_command(await self._post(url, payload, {}), "switchStorm")

    async def get_progressing_storms(self) -> list[StormEvent]:
        """Get storms Storm Hedge is currently tracking."""
        url = self.url_base + "hes-gateway/terminal/weather/getProgressingStormList"
        result = (await self._get(url, {"equipNo": self.gateway})).get("result") or []
        return [
            StormEvent(
                id=self._to_int(item.get("id")),
                severity=item.get("severity"),
                onset=item.get("onset"),
                duration_minutes=self._to_int(item.get("durationTime")),
            )
            for item in result
            if isinstance(item, dict)
        ]

    async def get_mode(self):
        """Get the current operating mode of the FranklinWH gateway."""
        mode_status = await self.get_mode_status()
        if mode_status.mode_key is None:
            raise RuntimeError("Unable to determine active mode")
        reserve = mode_status.current_reserve
        if reserve is None:
            raise RuntimeError(f"Unable to determine reserve for mode {mode_status.mode_key}")
        return (mode_status.mode_key, reserve)

    async def get_stats(self) -> Stats:
        """Get current statistics for the FHP.

        This includes instantaneous measurements for current power, as well as totals for today (in local time)
        """
        status_data, sw_data = await asyncio.gather(self._status(), self._switch_usage())
        data = status_data
        grid_status: GridStatus = GridStatus.NORMAL
        if "offgridreason" in data:
            grid_status = GridStatus.from_offgridreason(data["offgridreason"])
        elif data.get("elecnet_state") == 1:
            grid_status = GridStatus.DOWN

        apower_power_by_sn: dict[str, float] = {}
        fhp_sns = data.get("fhpSn", [])
        fhp_powers = data.get("fhpPower", [])
        for idx, sn in enumerate(fhp_sns):
            if idx < len(fhp_powers):
                apower_power_by_sn[str(sn)] = float(fhp_powers[idx])

        battery_charge_total = float(data.get("kwh_fhp_chg", 0.0))
        grid_export_total = float(data.get("kwh_uti_out", 0.0))

        grid_to_battery, solar_to_battery = self._normalize_energy_pair_to_total(
            float(data.get("gridChBat", 0.0)),
            float(data.get("soChBat", 0.0)),
            battery_charge_total,
        )
        solar_to_grid, battery_to_grid = self._normalize_energy_pair_to_total(
            float(data.get("soOutGrid", 0.0)),
            float(data.get("batOutGrid", 0.0)),
            grid_export_total,
        )

        return Stats(
            Current(
                float(data.get("p_sun", 0.0)),
                float(data.get("p_gen", 0.0)),
                int(data.get("genStat", 0)) > 1,
                float(data.get("p_fhp", 0.0)),
                float(data.get("p_uti", 0.0)),
                float(data.get("p_load", 0.0)),
                float(data.get("soc", 0.0)),
                float(sw_data.get("SW1ExpPower", 0.0)),
                float(sw_data.get("SW2ExpPower", 0.0)),
                float(sw_data.get("CarSWPower", 0.0)),
                grid_status,
                data.get("name"),
                apower_power_by_sn,
                self._to_int(data.get("mode")),
            ),
            Totals(
                battery_charge_total,
                float(data.get("kwh_fhp_di", 0.0)),
                float(data.get("kwh_uti_in", 0.0)),
                grid_export_total,
                float(data.get("kwh_sun", 0.0)),
                float(data.get("kwh_gen", 0.0)),
                float(data.get("kwh_load", 0.0)),
                float(sw_data.get("SW1ExpEnergy", 0.0)),
                float(sw_data.get("SW2ExpEnergy", 0.0)),
                float(sw_data.get("CarSWExpEnergy", 0.0)),
                float(sw_data.get("CarSWImpEnergy", 0.0)),
                float(data.get("kwhSolarLoad", 0.0)) / 1000,
                float(data.get("kwhGridLoad", 0.0)) / 1000,
                float(data.get("kwhFhpLoad", 0.0)) / 1000,
                float(data.get("kwhGenLoad", 0.0)) / 1000,
                grid_to_battery,
                solar_to_battery,
                solar_to_grid,
                battery_to_grid,
                float(data.get("t_amb", 0.0)),
            ),
        )

    @staticmethod
    def _normalize_energy_pair_to_total(
        first: float, second: float, total: float
    ) -> tuple[float, float]:
        """Normalize pair values that may be reported in kWh or Wh.

        Some firmware/API paths return these breakdown fields in kWh while
        others return Wh-equivalent values. Pick the scale that best matches
        the corresponding known total for this poll.
        """
        raw_sum = first + second
        scaled_sum = raw_sum / 1000.0

        if total > 0:
            raw_error = abs(raw_sum - total)
            scaled_error = abs(scaled_sum - total)
            if scaled_error + 1e-6 < raw_error:
                return first / 1000.0, second / 1000.0
            return first, second

        # Fallback when the reference total is zero/unavailable.
        if max(abs(first), abs(second)) >= 1000:
            return first / 1000.0, second / 1000.0
        return first, second

    @staticmethod
    def _round_int(value: float | int | str | None) -> int | None:
        """Round a numeric value to int, preserving None."""
        if value is None:
            return None
        return int(round(float(value)))

    @staticmethod
    def _to_int(value: float | int | str | None) -> int | None:
        """Convert API numeric values that may arrive as strings."""
        if value is None or value == "":
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            try:
                return int(float(value))
            except (TypeError, ValueError):
                return None

    @staticmethod
    def _parse_duration_to_minutes(value: str | None) -> int | None:
        """Parse duration text like '17 hour 57 minute' or '4 day 3 hour 0 minute'."""
        if not value:
            return None

        total_minutes = 0
        parts = value.replace(",", " ").split()
        idx = 0
        while idx < len(parts) - 1:
            token = parts[idx]
            unit = parts[idx + 1].lower()
            if not token.isdigit():
                idx += 1
                continue
            number = int(token)
            if unit.startswith("day"):
                total_minutes += number * 24 * 60
            elif unit.startswith("hour"):
                total_minutes += number * 60
            elif unit.startswith("min"):
                total_minutes += number
            idx += 2

        return total_minutes or None

    def next_snno(self):
        """Get the next sequence number for API requests."""
        self.snno += 1
        return self.snno

    def _build_payload(self, ty, data):
        raw = json.dumps(data, separators=(",", ":"))
        blob = raw.encode("utf-8")
        crc = to_hex(zlib.crc32(blob))
        ts = int(time.time())

        temp = json.dumps(
            {
                "lang": "EN_US",
                "cmdType": ty,
                "equipNo": self.gateway,
                "type": 0,
                "timeStamp": ts,
                "snno": self.next_snno(),
                "len": len(blob),
                "crc": crc,
                "dataArea": "DATA",
            }
        )
        # We do it this way because without a canonical way to generate JSON we can't risk reordering breaking the CRC.
        return temp.replace('"DATA"', raw)

    async def _mqtt_send(self, payload):
        url = DEFAULT_URL_BASE + "hes-gateway/terminal/sendMqtt"

        res = await self._post(url, payload)
        code = res.get("code")
        if code == 102:
            raise DeviceTimeoutException(res.get("message"))
        if code == 136:
            raise GatewayOfflineException(res.get("message"))
        if code != 200:
            raise ApiUnavailableException(f"{code}: {res.get('message')}")
        return res

    async def set_grid_status(self, status: GridStatus, soc: int = 5):
        """Set the grid status of the FranklinWH gateway.

        Parameters
        ----------
        status : GridStatus
            The desired grid status to set.
        """
        url = self.url_base + "hes-gateway/terminal/updateOffgrid"
        payload = {
            "gatewayId": self.gateway,
            "offgridSet": int(status != GridStatus.NORMAL),
            "offgridSoc": soc,
        }
        await self._post(url, json.dumps(payload))

    async def get_composite_info(self):
        """Get composite information about the FranklinWH gateway."""
        url = self.url_base + "hes-gateway/terminal/getDeviceCompositeInfo"
        params = {"refreshFlag": 1}
        return (await self._get(url, params))["result"]

    async def get_gateway_tou_list(self) -> dict:
        """Get mode configuration list, including active mode and reserve SOC values."""
        url = self.url_base + "hes-gateway/terminal/tou/getGatewayTouListV2"
        return (await self._post(url, None, {"showType": 1}))["result"]

    async def get_mode_status(self) -> ModeStatus:
        """Get current mode and reserve settings."""
        current_mode_id: int | None = None
        mode_key: str | None = None
        mode_name: str | None = None
        time_of_use_reserve: int | None = None
        self_consumption_reserve: int | None = None
        emergency_backup_reserve: int | None = None
        storm_hedge_enabled: bool | None = None
        tou_send_status: int | None = None
        stop_mode: int | None = None
        profiles: dict[int, str] = {}

        try:
            result = await self.get_gateway_tou_list()
            current_mode_id = self._to_int(result.get("currendId"))
            storm_flag = self._to_int(result.get("stromEn"))
            storm_hedge_enabled = None if storm_flag is None else bool(storm_flag)
            tou_send_status = self._to_int(result.get("touSendStatus"))
            stop_mode = self._to_int(result.get("stopMode"))

            for item in result.get("list", []):
                if not isinstance(item, dict):
                    continue
                work_mode = self._to_int(item.get("workMode"))
                this_mode_key = WORK_MODE_MAP.get(work_mode)
                if this_mode_key is None:
                    continue
                profile_id = self._to_int(item.get("id"))
                if profile_id is not None:
                    profiles[profile_id] = this_mode_key

                soc = self._reserve_soc_from_tou_item(item, this_mode_key)
                if this_mode_key == MODE_TIME_OF_USE:
                    time_of_use_reserve = soc
                elif this_mode_key == MODE_SELF_CONSUMPTION:
                    self_consumption_reserve = soc
                elif this_mode_key == MODE_EMERGENCY_BACKUP:
                    emergency_backup_reserve = soc

                if self._to_int(item.get("id")) == current_mode_id:
                    mode_key = this_mode_key
                    mode_name = MODE_LABELS.get(this_mode_key, item.get("name"))
        except Exception as err:
            self.logger.debug("Falling back from TOU list mode parsing: %s", err)

        # Fallback path for active mode only. Reserve values must come from
        # getGatewayTouListV2; older switch status fields can contain defaults.
        if mode_key is None:
            sw_status, composite = await asyncio.gather(
                self._switch_status(),
                self.get_composite_info(),
                return_exceptions=True,
            )

            sw_data: dict = {}
            if not isinstance(sw_status, Exception):
                sw_data = sw_status
                if current_mode_id is None and sw_data.get("runingMode") is not None:
                    current_mode_id = self._to_int(sw_data.get("runingMode"))

            if mode_key is None and not isinstance(composite, Exception):
                runtime = composite.get("runtimeData", {})
                current_work_mode = self._to_int(composite.get("currentWorkMode"))
                if current_work_mode is not None:
                    mode_key = WORK_MODE_MAP.get(current_work_mode)
                if mode_key is None:
                    mode_key = self._mode_key_from_name(runtime.get("name"))

            if mode_key is None and sw_data.get("runingMode") is not None:
                running_mode = self._to_int(sw_data.get("runingMode"))
                mode_key = MODE_MAP.get(running_mode) or WORK_MODE_MAP.get(running_mode)

            if mode_key is None and sw_data.get("name"):
                mode_key = self._mode_key_from_name(sw_data.get("name"))

        if mode_key is None and current_mode_id is not None:
            mode_key = MODE_MAP.get(current_mode_id)
        if mode_name is None and mode_key is not None:
            mode_name = MODE_LABELS.get(mode_key)

        return ModeStatus(
            mode_key=mode_key,
            mode_name=mode_name,
            current_mode_id=current_mode_id,
            time_of_use_reserve=time_of_use_reserve,
            self_consumption_reserve=self_consumption_reserve,
            emergency_backup_reserve=emergency_backup_reserve,
            storm_hedge_enabled=storm_hedge_enabled,
            tou_send_status=tou_send_status,
            stop_mode=stop_mode,
            profiles=profiles,
        )

    @staticmethod
    def _mode_key_from_name(name: str | None) -> str | None:
        """Best-effort map from runtime mode label to internal mode key."""
        if not name:
            return None
        lowered = name.lower()
        if "time" in lowered and "use" in lowered:
            return MODE_TIME_OF_USE
        if "self" in lowered:
            return MODE_SELF_CONSUMPTION
        if "backup" in lowered:
            return MODE_EMERGENCY_BACKUP
        return None

    @classmethod
    def _reserve_soc_from_tou_item(
        cls, item: dict, mode_key: str
    ) -> int | None:
        """Return reserve SOC from known TOU-list API field shapes."""
        for key in (
            "soc",
            "reserveSoc",
            "reserveSOC",
            "reserve_soc",
            "minSoc" if mode_key != MODE_EMERGENCY_BACKUP else "maxSoc",
            "minSOC" if mode_key != MODE_EMERGENCY_BACKUP else "maxSOC",
        ):
            value = cls._find_numeric_value(item, key)
            if value is not None:
                return cls._round_int(value)
        return None

    @classmethod
    def _find_numeric_value(cls, value: object, key: str) -> float | int | str | None:
        """Find a numeric API value by key in nested dict/list structures."""
        if isinstance(value, dict):
            if key in value and cls._to_float(value[key]) is not None:
                return value[key]
            for child in value.values():
                found = cls._find_numeric_value(child, key)
                if found is not None:
                    return found
        elif isinstance(value, list):
            for child in value:
                found = cls._find_numeric_value(child, key)
                if found is not None:
                    return found
        return None

    @staticmethod
    def _to_float(value: object) -> float | None:
        """Convert API numeric values that may arrive as strings."""
        if value is None or value == "":
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    async def get_device_overall_info(self) -> SystemOverview:
        """Get overall system values (battery count and total storage capacity)."""
        url = self.url_base + "hes-gateway/terminal/selectDeviceOverallInfo"
        result = (await self._get(url))["result"]
        return SystemOverview(
            apower_count=result.get("apowerCount"),
            total_storage_capacity=(
                float(result["totalPower"]) if result.get("totalPower") is not None else None
            ),
        )

    async def get_charge_power_details(self) -> ChargePowerDetails:
        """Get estimated backup runtime details."""
        url = self.url_base + "hes-gateway/terminal/chargePowerDetails"
        result = (await self._get(url))["result"]
        backup_text = result.get("currentTime")
        return ChargePowerDetails(
            estimated_backup_minutes=self._parse_duration_to_minutes(backup_text),
            estimated_backup_text=backup_text,
        )

    async def get_benefit_info(self) -> BenefitInfo:
        """Get daily savings information used by the app home card."""
        url = self.url_base + "hes-gateway/terminal/bill/electric/selectBenefitInfo"
        try:
            result = (await self._get(url))["result"]
        except Exception as err:
            self.logger.debug("Falling back to zero savings: %s", err)
            return BenefitInfo(savings_today=0.0, currency=None)

        savings_keys = (
            "batFeedEarnList",
            "batLoadEarnModList",
            "batLoadEarnList",
            "solarFeedEarnList",
            "solarLoadEarnList",
        )
        savings_today = 0.0
        has_value = False
        for key in savings_keys:
            values = result.get(key)
            if isinstance(values, list) and values:
                has_value = True
                savings_today += float(values[-1] or 0)

        return BenefitInfo(
            savings_today=savings_today if has_value else 0.0,
            currency=result.get("currency"),
        )

    async def set_generator(self, enabled: bool):
        """Enable or disable the generator on the FranklinWH gateway.

        Parameters
        ----------
        enabled : bool
            True to enable the generator, False to disable it.
        """
        url = self.url_base + "hes-gateway/terminal/updateIotGenerator"
        payload = {"manuSw": 1 + int(enabled), "gatewayId": self.gateway, "opt": 1}
        await self._post(url, json.dumps(payload))

    async def get_apowers_info(self) -> list[ApowerInfo]:
        """Get information about individual aPower battery units in the cluster."""
        url = self.url_base + "hes-gateway/terminal/obtainApowersInfo"
        result = (await self._get(url))["result"]
        return [
            ApowerInfo(
                apower_sn=item["apowerSn"],
                rated_power=item["ratedPower"],
                rated_capacity=item["ratedCapacity"],
                status=item["status"],
                remaining_power=item["remainingPower"],
                soc=item["soc"],
            )
            for item in result
        ]

    async def get_home_gateway_list(self):
        """Get the list of Home Gateways associated with the account.

        Returns:
        -------
        JSON payload containing the list of Home Gateway information
        - email account linked (binded), location, timezone, etc.
        - number of aGates, status (online/offline), model, firmware version, etc
        - connectivity type (4G/WiFi/Ethernet), etc
        """
        url = DEFAULT_URL_BASE + "hes-gateway/terminal/getHomeGatewayList"
        return (await self._get(url))["result"]


class UnknownMethodsClient(Client):
    """A client that also implements some methods that don't obviously work, for research purposes."""

    async def get_controllable_loads(self):
        """Get the list of controllable loads connected to the gateway."""
        url = (
            self.url_base
            + "hes-gateway/terminal/selectTerGatewayControlLoadByGatewayId"
        )
        params = {"id": self.gateway, "lang": "en_US"}
        headers = {"loginToken": self.token}
        res = await self.session.get(url, params=params, headers=headers)
        return res.json()

    async def get_accessory_list(self):
        """Get the list of accessories connected to the gateway."""
        url = self.url_base + "hes-gateway/terminal/getIotAccessoryList"
        params = {"gatewayId": self.gateway, "lang": "en_US"}
        headers = {"loginToken": self.token}
        res = await self.session.get(url, params=params, headers=headers)
        return res.json()

    async def get_equipment_list(self):
        """Get the list of equipment connected to the gateway."""
        url = self.url_base + "hes-gateway/manage/getEquipmentList"
        params = {"gatewayId": self.gateway, "lang": "en_US"}
        headers = {"loginToken": self.token}
        res = await self.session.get(url, params=params, headers=headers)
        return res.json()
