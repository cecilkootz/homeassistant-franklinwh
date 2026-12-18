"""DataUpdateCoordinator for FranklinWH."""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import timedelta
import logging
import time

import httpx

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.httpx_client import get_async_client
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_CONNECTION,
    CONF_HOST,
    CONF_MODBUS,
    CONF_SCAN_INTERVAL,
    CONNECTION_LOCAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    LOCAL_SCAN_INTERVAL,
    SOURCE_CLOUD,
    SOURCE_DIRECT_CONNECT,
    SOURCE_MODBUS,
)
from .franklinwh import Client, TokenFetcher, Mode
from .franklinwh.client import (
    AccountLockedException,
    ApiUnavailableException,
    ApowerInfo,
    BenefitInfo,
    ChargePowerDetails,
    DeviceTimeoutException,
    GatewayOfflineException,
    GridStatus,
    InvalidCredentialsException,
    ModeStatus,
    Stats,
    StormEvent,
    SwitchState,
    SystemOverview,
    TokenExpiredException,
    MODE_EMERGENCY_BACKUP,
    MODE_LABELS,
    MODE_SELF_CONSUMPTION,
    MODE_STORM_HEDGE,
    MODE_TIME_OF_USE,
    STORM_HEDGE_MODE_ID,
)
from .franklinwh.local import (
    STARTUP_MODE_ID,
    DirectConnectClient,
    DirectConnectError,
    LocalError,
    ModbusSnapshot,
    SunSpecClient,
    mode_status_from_local,
    select_local_profile,
    stats_from_local,
    stats_from_modbus,
)

# Errors that represent a temporarily slow/unreachable gateway or cloud rather
# than a real fault. These are common and self-recover, so they are retried
# inline and logged quietly instead of as warnings.
# ApiUnavailableException covers AuthServiceUnavailableException, i.e. the login
# endpoint being down, which says nothing about the credentials.
TRANSIENT_ERRORS = (
    DeviceTimeoutException,
    GatewayOfflineException,
    TokenExpiredException,
    ApiUnavailableException,
    httpx.TransportError,
)

# A rejected login only becomes a reauth prompt once it has persisted for both
# this many updates and this long. The cloud hands out spurious 401s during its
# own outages, and reauth stops polling entirely until a human notices.
AUTH_FAILURE_THRESHOLD = 3
AUTH_FAILURE_GRACE = 15 * 60

# Auth-failure bookkeeping lives here rather than on the coordinator: a failed
# setup builds a new coordinator on every retry, which would otherwise reset the
# grace period and make it unreachable.
AUTH_STATE_KEY = f"{DOMAIN}_auth_state"

# Storms are listed before Storm Hedge takes over, so poll for them while it is
# enabled, but only every few minutes until one is active.
STORM_LIST_INTERVAL = 10 * 60

# The cloud acknowledges a mode change before the gateway applies it.
MODE_CONFIRM_ATTEMPTS = 5
MODE_CONFIRM_DELAY = 3.0

MODE_STRING_TO_KEY = {
    "self_use": MODE_SELF_CONSUMPTION,
    "self_consumption": MODE_SELF_CONSUMPTION,
    "backup": MODE_EMERGENCY_BACKUP,
    "emergency_backup": MODE_EMERGENCY_BACKUP,
    "clean_backup": MODE_EMERGENCY_BACKUP,
    "time_of_use": MODE_TIME_OF_USE,
}

# Backup mode's reserve is fixed by the system; only these modes accept a new
# reserve value.
RESERVE_ADJUSTABLE_MODES = {"self_use", "self_consumption", "time_of_use"}
RESERVE_WORK_MODES = {MODE_TIME_OF_USE: 1, MODE_SELF_CONSUMPTION: 2}
MODE_WORK_MODES = {**RESERVE_WORK_MODES, MODE_EMERGENCY_BACKUP: 3}

_LOGGER = logging.getLogger(__name__)


class FranklinWHData:
    """Class to hold FranklinWH data."""

    def __init__(
        self,
        stats: Stats,
        switch_state: tuple[bool, bool, bool] | None = None,
        apowers_info: list[ApowerInfo] | None = None,
        mode_status: ModeStatus | None = None,
        system_overview: SystemOverview | None = None,
        benefit_info: BenefitInfo | None = None,
        charge_power_details: ChargePowerDetails | None = None,
        running_mode_id: int | None = None,
        storms: list[StormEvent] | None = None,
        source: str = SOURCE_CLOUD,
    ) -> None:
        """Initialize the data class."""
        self.stats = stats
        self.switch_state = switch_state or (False, False, False)
        self.apowers_info = apowers_info or []
        self.mode_status = mode_status
        self.system_overview = system_overview
        self.benefit_info = benefit_info
        self.charge_power_details = charge_power_details
        self.running_mode_id = running_mode_id
        self.storms = storms or []
        self.source = source

    @property
    def storm_hedge_active(self) -> bool | None:
        """Return whether Storm Hedge has overridden the configured mode."""
        if self.running_mode_id is None:
            return None
        return self.running_mode_id == STORM_HEDGE_MODE_ID

    @property
    def running_mode_key(self) -> str | None:
        """Return the mode the gateway is actually running."""
        if self.storm_hedge_active:
            return MODE_STORM_HEDGE
        if self.running_mode_id is None or self.mode_status is None:
            return None
        return self.mode_status.profiles.get(self.running_mode_id)

    def replace(self, **changes) -> FranklinWHData:
        """Return a copy with some fields changed."""
        return FranklinWHData(**{**vars(self), **changes})


@dataclasses.dataclass
class LocalReadings:
    """One poll's Direct Connect replies; only power_flow is required."""

    power_flow: dict
    mode_list: dict | None
    meter: dict | None
    grid: dict | None
    offgrid: dict | None


class FranklinWHCoordinator(DataUpdateCoordinator[FranklinWHData]):
    """Class to manage fetching FranklinWH data."""

    def __init__(
        self,
        hass: HomeAssistant,
        username: str,
        password: str,
        gateway_id: str,
        config_entry: ConfigEntry | None = None,
    ) -> None:
        """Initialize the coordinator."""
        self.username = username
        self.password = password
        self.gateway_id = gateway_id

        # Store credentials for lazy client initialization
        # Client will be created in executor during first update to avoid blocking
        self.token_fetcher: TokenFetcher = None  # type: ignore  # noqa: PGH003
        self.client: Client = None  # type: ignore  # noqa: PGH003
        self._client_lock = False

        options = config_entry.options if config_entry else {}
        self._cloud_interval = options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        host = options.get(CONF_HOST) if options.get(CONF_CONNECTION) == CONNECTION_LOCAL else None
        self.direct_connect = DirectConnectClient(host, gateway_id) if host else None
        self.modbus = SunSpecClient(host) if host and options.get(CONF_MODBUS, True) else None
        # In local mode the cloud is refreshed on its own, slower schedule.
        self._cloud_data: FranklinWHData | None = None
        self._cloud_fetched_at: float | None = None

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(
                seconds=LOCAL_SCAN_INTERVAL if host else self._cloud_interval
            ),
            # Keep entities available during temporary failures
            # Only mark unavailable after 3 consecutive failures (3 minutes)
            always_update=False,
            config_entry=config_entry,
        )

        self._http_session = get_async_client(hass)

        # Track consecutive failures
        self._consecutive_failures = 0
        self._max_failures = 3

        # Inline retries for the primary stats fetch when the gateway reports a
        # transient timeout. Kept short so the whole update stays well within
        # the scan interval.
        self._stats_retries = 2
        self._stats_retry_delay = 3.0

        self._storms_fetched_at: float | None = None
        self._storms_active = False

    async def _async_update_data(self) -> FranklinWHData:
        """Fetch data from FranklinWH API."""
        try:
            # Initialize client on first run (non-blocking with injected HA httpx session)
            if self.client is None and not self._client_lock:
                self._client_lock = True
                try:
                    self.token_fetcher = TokenFetcher(
                        self.username, self.password, session=self._http_session
                    )
                    self.client = Client(
                        self.token_fetcher, self.gateway_id, session=self._http_session
                    )
                except Exception as err:
                    self._client_lock = False
                    raise UpdateFailed(f"Failed to initialize client: {err}") from err

            if self.direct_connect is None:
                data = await self._with_storms(await self._fetch_cloud())
            else:
                data = await self._update_local()

            # Reset failure counters on success
            self._consecutive_failures = 0
            self._auth_state().clear()
            return data

        except InvalidCredentialsException as err:
            return self._handle_auth_failure(err)

        except AccountLockedException as err:
            # A lockout is usually the cloud rate-limiting us, and re-entering
            # the same credentials cannot clear one, so back off rather than
            # prompt. It still counts toward the grace period: if the lock
            # followed genuinely bad credentials, the first rejection after it
            # expires escalates straight away.
            _LOGGER.warning(
                "FranklinWH account is temporarily locked, backing off: %s", err
            )
            return self._handle_auth_failure(err, escalate=False)

        except Exception as err:
            return self._handle_update_failure(err)

    async def _fetch_cloud(self) -> FranklinWHData:
        """Fetch everything from the cloud."""
        # Fetch stats (async method in franklinwh 1.0.0+)
        stats = await self._get_stats_with_retry()

        if stats is None:
            raise UpdateFailed("Failed to fetch stats from FranklinWH API")

        _LOGGER.debug(
            "[cloud] metrics collected: battery_soc=%.1f%% solar=%.3fkW grid=%.3fkW "
            "battery=%.3fkW home_load=%.3fkW switch1=%.3fkW switch2=%.3fkW | "
            "totals: solar=%.2fkWh grid_import=%.2fkWh grid_export=%.2fkWh "
            "batt_charge=%.2fkWh batt_discharge=%.2fkWh home_use=%.2fkWh",
            stats.current.battery_soc if stats.current else float("nan"),
            stats.current.solar_production if stats.current else float("nan"),
            stats.current.grid_use if stats.current else float("nan"),
            stats.current.battery_use if stats.current else float("nan"),
            stats.current.home_load if stats.current else float("nan"),
            stats.current.switch_1_load if stats.current else float("nan"),
            stats.current.switch_2_load if stats.current else float("nan"),
            stats.totals.solar if stats.totals else float("nan"),
            stats.totals.grid_import if stats.totals else float("nan"),
            stats.totals.grid_export if stats.totals else float("nan"),
            stats.totals.battery_charge if stats.totals else float("nan"),
            stats.totals.battery_discharge if stats.totals else float("nan"),
            stats.totals.home_use if stats.totals else float("nan"),
        )

        (
            switch_state_res,
            apowers_info_res,
            mode_status_res,
            system_overview_res,
            benefit_info_res,
            charge_power_details_res,
        ) = await asyncio.gather(
            self.client.get_smart_switch_state(),
            self.client.get_apowers_info(),
            self.client.get_mode_status(),
            self.client.get_device_overall_info(),
            self.client.get_benefit_info(),
            self.client.get_charge_power_details(),
            return_exceptions=True,
        )

        switch_state = (
            None if isinstance(switch_state_res, Exception) else switch_state_res
        )
        if isinstance(switch_state_res, Exception):
            _LOGGER.debug("Failed to fetch switch state: %s", switch_state_res)

        apowers_info = (
            None if isinstance(apowers_info_res, Exception) else apowers_info_res
        )
        if isinstance(apowers_info_res, Exception):
            _LOGGER.debug("Failed to fetch apowers info: %s", apowers_info_res)

        mode_status = (
            None if isinstance(mode_status_res, Exception) else mode_status_res
        )
        if isinstance(mode_status_res, Exception):
            _LOGGER.debug("Failed to fetch mode status: %s", mode_status_res)
        elif mode_status and self.data and self.data.mode_status:
            prev_mode = self.data.mode_status
            mode_status.mode_key = mode_status.mode_key or prev_mode.mode_key
            mode_status.mode_name = mode_status.mode_name or prev_mode.mode_name
            mode_status.current_mode_id = (
                mode_status.current_mode_id
                if mode_status.current_mode_id is not None
                else prev_mode.current_mode_id
            )

        system_overview = (
            None
            if isinstance(system_overview_res, Exception)
            else system_overview_res
        )
        if isinstance(system_overview_res, Exception):
            _LOGGER.debug(
                "Failed to fetch system overview: %s", system_overview_res
            )

        benefit_info = (
            None if isinstance(benefit_info_res, Exception) else benefit_info_res
        )
        if isinstance(benefit_info_res, Exception):
            _LOGGER.debug("Failed to fetch benefit info: %s", benefit_info_res)
            benefit_info = self.data.benefit_info if self.data else None

        charge_power_details = (
            None
            if isinstance(charge_power_details_res, Exception)
            else charge_power_details_res
        )
        if isinstance(charge_power_details_res, Exception):
            _LOGGER.debug(
                "Failed to fetch charge power details: %s",
                charge_power_details_res,
            )
            charge_power_details = (
                self.data.charge_power_details if self.data else None
            )

        # Enrich per-battery entries with real-time power from runtime status.
        if apowers_info and stats.current.apower_power_by_sn:
            for apower in apowers_info:
                apower.current_power = stats.current.apower_power_by_sn.get(
                    apower.apower_sn
                )

        # The gateway intermittently omits its running mode; holding the last
        # value keeps the Storm Hedge indicator from flickering.
        running_mode_id = stats.current.running_mode_id
        if running_mode_id is None and self.data:
            running_mode_id = self.data.running_mode_id

        return FranklinWHData(
            stats=stats,
            switch_state=switch_state,
            apowers_info=apowers_info,
            mode_status=mode_status,
            system_overview=system_overview,
            benefit_info=benefit_info,
            charge_power_details=charge_power_details,
            running_mode_id=running_mode_id,
            storms=self.data.storms if self.data else [],
        )


    async def _with_storms(self, data: FranklinWHData) -> FranklinWHData:
        return data.replace(
            storms=await self._fetch_storms(data.running_mode_id, data.mode_status)
        )

    async def _update_local(self) -> FranklinWHData:
        """Poll locally, refreshing cloud-only data on the cloud's schedule.

        Direct Connect is preferred, then Modbus for the core readings, then
        the cloud for everything when neither local path answers.
        """
        readings = await self._read_direct_connect()
        snapshot = None
        if readings is None and self.modbus is not None and self.data is not None:
            snapshot = await self._read_modbus()
        have_local = readings is not None or snapshot is not None

        now = time.monotonic()
        cloud = self._cloud_data
        if (
            cloud is None
            or not have_local
            or self._cloud_fetched_at is None
            or now - self._cloud_fetched_at >= self._cloud_interval
        ):
            # Back off on failure too, so a cloud outage isn't hit every poll.
            self._cloud_fetched_at = now
            try:
                cloud = self._cloud_data = await self._fetch_cloud()
            except Exception as err:
                if not have_local:
                    raise
                _LOGGER.debug("Cloud refresh failed; continuing with local data: %s", err)

        if readings is not None:
            data = self._merge_local(readings, cloud)
        elif snapshot is not None:
            assert self.data is not None
            data = self.data.replace(
                stats=stats_from_modbus(snapshot, self.data.stats), source=SOURCE_MODBUS
            )
        else:
            assert cloud is not None
            data = cloud
        return await self._with_storms(data)

    async def _read_direct_connect(self) -> LocalReadings | None:
        assert self.direct_connect is not None
        try:
            power_flow = await self.direct_connect.power_flow()
        except LocalError as err:
            _LOGGER.debug("Direct Connect unavailable: %s", err)
            return None
        optional = await asyncio.gather(
            self.direct_connect.mode_list(),
            self.direct_connect.circuit_meter(),
            self.direct_connect.grid_info(),
            self.direct_connect.offgrid(),
            return_exceptions=True,
        )
        for result in optional:
            if isinstance(result, Exception):
                _LOGGER.debug("Direct Connect read failed: %s", result)
        return LocalReadings(
            power_flow, *(None if isinstance(r, Exception) else r for r in optional)
        )

    async def _read_modbus(self) -> ModbusSnapshot | None:
        assert self.modbus is not None
        try:
            return await self.modbus.snapshot()
        except LocalError as err:
            _LOGGER.debug("Modbus unavailable: %s", err)
            return None

    def _merge_local(
        self, readings: LocalReadings, cloud: FranklinWHData | None
    ) -> FranklinWHData:
        """Combine Direct Connect readings with the cloud-only data."""
        stats = stats_from_local(
            readings.power_flow,
            readings.meter,
            readings.grid,
            readings.offgrid,
            cloud.stats.totals if cloud and cloud.stats else None,
        )
        previous = self.data or cloud
        if readings.mode_list is not None:
            mode_status = mode_status_from_local(
                readings.mode_list, cloud.mode_status if cloud else None
            )
        else:
            mode_status = previous.mode_status if previous else None

        pro_load = readings.power_flow.get("pro_load")
        if isinstance(pro_load, list) and len(pro_load) == 3:
            switch_state = SwitchState([x == 1 for x in pro_load])
        else:
            switch_state = previous.switch_state if previous else None

        running_mode_id = stats.current.running_mode_id
        if running_mode_id is None and previous:
            running_mode_id = previous.running_mode_id

        return FranklinWHData(
            stats=stats,
            switch_state=switch_state,
            apowers_info=self._local_apowers(cloud.apowers_info if cloud else [], stats),
            mode_status=mode_status,
            system_overview=cloud.system_overview if cloud else None,
            benefit_info=cloud.benefit_info if cloud else None,
            charge_power_details=cloud.charge_power_details if cloud else None,
            running_mode_id=running_mode_id,
            storms=previous.storms if previous else [],
            source=SOURCE_DIRECT_CONNECT,
        )

    @staticmethod
    def _local_apowers(apowers: list[ApowerInfo], stats: Stats) -> list[ApowerInfo]:
        """Update the cloud's aPower list with live local power and SoC."""
        power = stats.current.apower_power_by_sn or {}
        soc = stats.current.apower_soc_by_sn or {}
        updated = []
        for apower in apowers:
            changes: dict = {"current_power": power.get(apower.apower_sn, apower.current_power)}
            if apower.apower_sn in soc:
                changes["soc"] = soc[apower.apower_sn]
                changes["remaining_power"] = apower.rated_capacity * soc[apower.apower_sn] / 100
            updated.append(dataclasses.replace(apower, **changes))
        return updated

    async def _fetch_storms(
        self, running_mode_id: int | None, mode_status: ModeStatus | None
    ) -> list[StormEvent]:
        """Return storms Storm Hedge is tracking, polling sparingly while idle."""
        previous = self.data.storms if self.data else []
        active = running_mode_id == STORM_HEDGE_MODE_ID
        enabled = mode_status is not None and mode_status.storm_hedge_enabled
        if not active and not enabled:
            self._storms_fetched_at = None
            return []

        now = time.monotonic()
        # While active, follow the cloud's schedule (every poll in cloud mode);
        # a change between idle and active fetches straight away.
        interval = self._cloud_interval * 0.9 if active else STORM_LIST_INTERVAL
        if (
            self._storms_fetched_at is not None
            and now - self._storms_fetched_at < interval
            and active == self._storms_active
        ):
            return previous
        self._storms_active = active

        try:
            storms = await self.client.get_progressing_storms()
        except Exception as err:  # noqa: BLE001 - storms are supplementary
            _LOGGER.debug("Failed to fetch storm list: %s", err)
            return previous
        self._storms_fetched_at = now
        return storms

    async def _get_stats_with_retry(self) -> Stats | None:
        """Fetch stats, retrying transient gateway timeouts inline.

        A single slow response from the gateway is common and usually succeeds
        on a quick retry, so it is handled here instead of counting against the
        consecutive-failure budget.
        """
        last_err: Exception | None = None
        for attempt in range(self._stats_retries + 1):
            try:
                return await self.client.get_stats()
            except TRANSIENT_ERRORS as err:
                last_err = err
                if attempt < self._stats_retries:
                    _LOGGER.debug(
                        "Transient gateway error fetching stats (try %d/%d): %s; "
                        "retrying in %.1fs",
                        attempt + 1,
                        self._stats_retries + 1,
                        err,
                        self._stats_retry_delay,
                    )
                    await asyncio.sleep(self._stats_retry_delay)
        # Exhausted inline retries; let the caller's failure handling take over.
        assert last_err is not None
        raise last_err

    def _auth_state(self) -> dict:
        """Return the shared auth-failure bookkeeping for this config entry."""
        store = self.hass.data.setdefault(AUTH_STATE_KEY, {})
        key = self.config_entry.entry_id if self.config_entry else self.gateway_id
        return store.setdefault(key, {})

    def _handle_auth_failure(
        self, err: Exception, escalate: bool = True
    ) -> FranklinWHData:
        """Account for the cloud rejecting our credentials.

        Reauth stops polling until someone re-enters credentials by hand, so a
        rejection is only escalated once it has outlived a transient upstream
        problem. Until then it is treated as an ordinary failure and polling
        continues, which is how a spurious 401 recovers on its own.
        """
        state = self._auth_state()
        now = time.monotonic()
        failures = state.get("failures", 0) + 1
        first_at = state.setdefault("first_at", now)
        state["failures"] = failures
        elapsed = now - first_at

        if not escalate:
            return self._handle_update_failure(err, already_logged=True)

        if failures >= AUTH_FAILURE_THRESHOLD and elapsed >= AUTH_FAILURE_GRACE:
            raise ConfigEntryAuthFailed(
                f"Credentials rejected {failures} times over "
                f"{elapsed / 60:.0f} minutes: {err}"
            )

        _LOGGER.warning(
            "Credentials rejected (%d/%d over %.0f of %.0f minutes), retrying before "
            "asking for reauthentication: %s",
            failures,
            AUTH_FAILURE_THRESHOLD,
            elapsed / 60,
            AUTH_FAILURE_GRACE / 60,
            err,
        )
        return self._handle_update_failure(err, already_logged=True)

    def _handle_update_failure(
        self, err: Exception, already_logged: bool = False
    ) -> FranklinWHData:
        """Account for a failed update.

        While under the failure threshold (and we have prior data), the last
        known data is returned to keep entities available. Transient gateway
        hiccups are logged at debug level to avoid noise; only a sustained
        outage that actually marks the device unavailable is logged louder.
        """
        self._consecutive_failures += 1
        transient = isinstance(err, TRANSIENT_ERRORS)

        if self._consecutive_failures < self._max_failures and self.data is not None:
            if not already_logged:
                log = _LOGGER.debug if transient else _LOGGER.warning
                log(
                    "API error (attempt %d/%d), keeping last known data: %s",
                    self._consecutive_failures,
                    self._max_failures,
                    err,
                )
            return self.data

        _LOGGER.error(
            "Error communicating with API after %d/%d attempts, marking unavailable: %s",
            self._consecutive_failures,
            self._max_failures,
            err,
        )
        raise UpdateFailed(f"Error communicating with API: {err}") from err

    async def async_set_switch_state(self, switches: tuple[bool | None, ...]) -> None:
        """Set the state of smart switches, locally when possible."""
        if self.direct_connect is not None:
            try:
                await self.direct_connect.set_smart_circuits(switches)
            except LocalError as err:
                _LOGGER.warning("Local smart circuit change failed, using the cloud: %s", err)
            else:
                await self.async_request_refresh()
                return
        await self.client.set_smart_switch_state(switches)
        await self.async_request_refresh()

    async def async_set_grid_status(self, status: GridStatus) -> None:
        """Disconnect from or reconnect to the grid, locally when possible."""
        if self.direct_connect is not None:
            try:
                await self.direct_connect.set_offgrid(status != GridStatus.NORMAL)
            except LocalError as err:
                _LOGGER.warning("Local grid change failed, using the cloud: %s", err)
            else:
                await self.async_request_refresh()
                return
        await self.client.set_grid_status(status)
        await self.async_request_refresh()

    def _ensure_not_storm_overridden(self) -> None:
        """Refuse mode writes while Storm Hedge is in charge.

        The cloud accepts them, but the gateway keeps running Storm Hedge until
        the storm passes, so the change would look applied when it is not.
        """
        if self.data and self.data.storm_hedge_active:
            raise HomeAssistantError(
                "Storm Hedge is holding the battery in backup for a storm. The "
                "gateway returns to its scheduled mode when the storm ends; turn "
                "off Storm Hedge to change modes now."
            )

    async def _confirm_running_mode(self, mode_key: str) -> bool | None:
        """Wait for the gateway to report running the requested mode.

        Returns None when the gateway never reports a running mode, so the
        change cannot be confirmed either way.
        """
        reported = False
        for attempt in range(MODE_CONFIRM_ATTEMPTS):
            if attempt:
                await asyncio.sleep(MODE_CONFIRM_DELAY)
            try:
                profiles, running_id = await self._read_running_mode()
            except TRANSIENT_ERRORS as err:
                _LOGGER.debug("Could not read running mode: %s", err)
                continue
            if running_id is None:
                continue
            reported = True
            if profiles.get(running_id) == mode_key:
                return True
        return False if reported else None

    async def _read_running_mode(self) -> tuple[dict[int, str], int | None]:
        """Return the mode profiles and the running mode id, locally when possible."""
        if self.direct_connect is not None:
            try:
                power_flow, mode_list = await asyncio.gather(
                    self.direct_connect.power_flow(), self.direct_connect.mode_list()
                )
            except LocalError as err:
                _LOGGER.debug("Could not read running mode locally: %s", err)
            else:
                mode = power_flow.get("mode")
                running_id = None if mode in (None, STARTUP_MODE_ID) else int(mode)
                return mode_status_from_local(mode_list, None).profiles, running_id
        mode_status, running_id = await asyncio.gather(
            self.client.get_mode_status(), self.client.get_running_mode_id()
        )
        return mode_status.profiles, running_id

    async def _set_mode_locally(self, mode_key: str) -> bool:
        """Switch mode over Direct Connect; return whether the gateway applied it.

        The local switch sends only the profile id, so reserves are untouched.
        """
        assert self.direct_connect is not None
        mode_list = await self.direct_connect.mode_list()
        profile_id = select_local_profile(mode_list, MODE_WORK_MODES[mode_key])
        if profile_id is None:
            raise DirectConnectError(f"no local profile for {mode_key}")
        await self.direct_connect.set_mode(profile_id)
        return await self._confirm_running_mode(mode_key) is True

    async def async_set_operation_mode(self, mode: str) -> None:
        """Set the operation mode and wait for the gateway to apply it."""
        mode_map = {
            "self_use": Mode.self_consumption,
            "backup": Mode.emergency_backup,
            "time_of_use": Mode.time_of_use,
            # The library has no separate clean_backup mode.
            "clean_backup": Mode.emergency_backup,
        }
        if mode not in mode_map:
            raise ValueError(f"Invalid mode: {mode}")
        self._ensure_not_storm_overridden()
        mode_key = MODE_STRING_TO_KEY[mode]

        if self.direct_connect is not None:
            try:
                applied = await self._set_mode_locally(mode_key)
            except LocalError as err:
                _LOGGER.warning("Local mode change failed, using the cloud: %s", err)
            else:
                if applied:
                    await self.async_request_refresh()
                    _LOGGER.info("Set operation mode to %s locally", mode)
                    return
                _LOGGER.warning(
                    "Gateway did not apply the local change to %s; using the cloud", mode
                )

        try:
            mode_status = await self.client.get_mode_status()
        except Exception as err:
            raise RuntimeError(
                "Unable to fetch API reserve values before switching modes"
            ) from err

        reserve = {
            MODE_SELF_CONSUMPTION: mode_status.self_consumption_reserve,
            MODE_TIME_OF_USE: mode_status.time_of_use_reserve,
            MODE_EMERGENCY_BACKUP: mode_status.emergency_backup_reserve,
        }[mode_key]
        if reserve is None:
            raise RuntimeError(f"Unable to determine API reserve value for mode {mode}")

        try:
            await self.client.set_mode(mode_map[mode](soc=reserve))
        except TRANSIENT_ERRORS as err:
            # The cloud can time out after the gateway has already switched.
            _LOGGER.warning(
                "Error setting mode to %s, checking whether it applied: %s", mode, err
            )
            if not await self._confirm_running_mode(mode_key):
                raise
        else:
            confirmed = await self._confirm_running_mode(mode_key)
            if confirmed is False:
                await self.async_request_refresh()
                raise HomeAssistantError(
                    f"The cloud accepted the change to {MODE_LABELS[mode_key]}, but the "
                    f"gateway had not applied it after "
                    f"{MODE_CONFIRM_ATTEMPTS * MODE_CONFIRM_DELAY:.0f} seconds. It may "
                    "still apply; check the FranklinWH app for a pending change."
                )
            if confirmed is None:
                _LOGGER.debug("Gateway does not report its running mode; not confirmed")

        await self.async_request_refresh()
        _LOGGER.info("Set operation mode to %s", mode)

    async def async_set_storm_hedge(self, enabled: bool) -> None:
        """Turn Storm Hedge on or off."""
        await self.client.set_storm_hedge(enabled)
        # getGatewayTouListV2 can take a minute to reflect the change.
        if self.data and self.data.mode_status:
            self._set_updated_mode_status(
                dataclasses.replace(self.data.mode_status, storm_hedge_enabled=enabled)
            )
        await self.async_request_refresh()

    def _set_updated_mode_status(self, mode_status: ModeStatus) -> None:
        """Update coordinator data with a new mode status."""
        if not self.data:
            return

        self.async_set_updated_data(self.data.replace(mode_status=mode_status))

    async def _set_reserve(self, mode_key: str, reserve_percent: int) -> None:
        """Set a mode's reserve and confirm the cloud stored it."""
        await self.client.set_reserve(RESERVE_WORK_MODES[mode_key], reserve_percent)
        for attempt in range(MODE_CONFIRM_ATTEMPTS):
            if attempt:
                await asyncio.sleep(MODE_CONFIRM_DELAY)
            try:
                status = await self.client.get_mode_status()
            except TRANSIENT_ERRORS as err:
                _LOGGER.debug("Could not read back reserve: %s", err)
                continue
            stored = (
                status.time_of_use_reserve
                if mode_key == MODE_TIME_OF_USE
                else status.self_consumption_reserve
            )
            if stored == reserve_percent:
                self._set_updated_mode_status(status)
                return
        raise HomeAssistantError(
            f"The cloud accepted a {reserve_percent}% reserve for "
            f"{MODE_LABELS[mode_key]}, but still reports the old value."
        )

    async def async_set_mode_reserve(self, mode: str, reserve_percent: int) -> None:
        """Set reserve percentage for a specific mode without switching to it."""
        if mode in MODE_STRING_TO_KEY and mode not in RESERVE_ADJUSTABLE_MODES:
            raise ValueError(
                f"Reserve cannot be changed for mode {mode}; only self-consumption "
                "and time of use reserves are adjustable"
            )
        if mode not in RESERVE_ADJUSTABLE_MODES:
            raise ValueError(f"Invalid mode: {mode}")

        await self._set_reserve(MODE_STRING_TO_KEY[mode], reserve_percent)
        await self.async_request_refresh()
        _LOGGER.info("Set reserve for mode %s to %d%%", mode, reserve_percent)

    async def async_set_battery_reserve(self, reserve_percent: int) -> None:
        """Set the reserve of the currently selected mode."""
        try:
            current_mode_key, _ = await self.client.get_mode()
        except Exception as err:
            raise RuntimeError(
                "Unable to fetch API mode and reserve before setting reserve"
            ) from err

        if current_mode_key == MODE_EMERGENCY_BACKUP:
            raise ValueError("Reserve cannot be changed while the system is in backup mode")
        if current_mode_key not in RESERVE_WORK_MODES:
            raise RuntimeError(
                f"Unable to determine API mode for reserve update: {current_mode_key}"
            )

        await self._set_reserve(current_mode_key, reserve_percent)
        await self.async_request_refresh()
        _LOGGER.info("Set battery reserve to %d%%", reserve_percent)
