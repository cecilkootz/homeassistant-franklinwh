#!/usr/bin/env python3
"""Lightweight checks for FranklinWH API-backed mode values."""

from __future__ import annotations

import asyncio
import importlib.util
import logging
from pathlib import Path
import sys
import types
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "franklin_wh"
CLIENT_PACKAGE = "franklinwh_check"
COORD_PACKAGE = "franklinwh_coord_check"


def _load_module(name: str, path: Path) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _stub_httpx() -> None:
    httpx = types.ModuleType("httpx")
    httpx.AsyncClient = object
    httpx.Request = object
    httpx.Response = object
    httpx.Timeout = lambda *args, **kwargs: None

    class TransportError(Exception):
        pass

    httpx.TransportError = TransportError
    sys.modules["httpx"] = httpx


def _stub_homeassistant() -> None:
    homeassistant = types.ModuleType("homeassistant")
    config_entries = types.ModuleType("homeassistant.config_entries")
    core = types.ModuleType("homeassistant.core")
    exceptions = types.ModuleType("homeassistant.exceptions")
    helpers = types.ModuleType("homeassistant.helpers")
    httpx_client = types.ModuleType("homeassistant.helpers.httpx_client")
    update_coordinator = types.ModuleType(
        "homeassistant.helpers.update_coordinator"
    )

    class DataUpdateCoordinator:
        @classmethod
        def __class_getitem__(cls, _: Any) -> type:
            return cls

        def async_set_updated_data(self, data: Any) -> None:
            self.data = data

    class UpdateFailed(Exception):
        pass

    class ConfigEntryAuthFailed(Exception):
        pass

    class HomeAssistantError(Exception):
        pass

    config_entries.ConfigEntry = object
    core.HomeAssistant = object
    exceptions.ConfigEntryAuthFailed = ConfigEntryAuthFailed
    exceptions.HomeAssistantError = HomeAssistantError
    httpx_client.get_async_client = lambda _: None
    update_coordinator.DataUpdateCoordinator = DataUpdateCoordinator
    update_coordinator.UpdateFailed = UpdateFailed

    sys.modules["homeassistant"] = homeassistant
    sys.modules["homeassistant.config_entries"] = config_entries
    sys.modules["homeassistant.core"] = core
    sys.modules["homeassistant.exceptions"] = exceptions
    sys.modules["homeassistant.helpers"] = helpers
    sys.modules["homeassistant.helpers.httpx_client"] = httpx_client
    sys.modules["homeassistant.helpers.update_coordinator"] = update_coordinator


def load_client_module() -> types.ModuleType:
    _stub_httpx()
    package = types.ModuleType(CLIENT_PACKAGE)
    package.__path__ = []
    sys.modules[CLIENT_PACKAGE] = package
    _load_module(f"{CLIENT_PACKAGE}.api", COMPONENT / "franklinwh" / "api.py")
    return _load_module(
        f"{CLIENT_PACKAGE}.client", COMPONENT / "franklinwh" / "client.py"
    )


def load_coordinator_module(client: types.ModuleType) -> types.ModuleType:
    _stub_homeassistant()
    package = types.ModuleType(COORD_PACKAGE)
    package.__path__ = []
    sys.modules[COORD_PACKAGE] = package

    franklinwh = types.ModuleType(f"{COORD_PACKAGE}.franklinwh")
    franklinwh.Client = client.Client
    franklinwh.TokenFetcher = client.TokenFetcher
    franklinwh.Mode = client.Mode
    sys.modules[f"{COORD_PACKAGE}.franklinwh"] = franklinwh
    sys.modules[f"{COORD_PACKAGE}.franklinwh.client"] = client

    _load_module(f"{COORD_PACKAGE}.const", COMPONENT / "const.py")
    return _load_module(f"{COORD_PACKAGE}.coordinator", COMPONENT / "coordinator.py")


async def main() -> None:
    logging.disable(logging.CRITICAL)
    client = load_client_module()

    class FakeClient(client.Client):
        def __init__(self) -> None:
            self.gateway = "gateway-1"
            self.url_base = client.DEFAULT_URL_BASE
            self.logger = logging.getLogger("franklinwh-check")
            self.tou_data: dict[str, Any] = {}
            self.switch_status: dict[str, Any] | Exception = RuntimeError("unused")
            self.composite: dict[str, Any] | Exception = RuntimeError("unused")
            self.posts: list[tuple[str, Any, dict[str, Any] | None]] = []
            self.response: dict[str, Any] = {"code": 200}
            self.storm_settings: dict[str, Any] = {}

        async def get_gateway_tou_list(self) -> dict[str, Any]:
            return self.tou_data

        async def get_storm_settings(self) -> dict[str, Any]:
            return self.storm_settings

        async def _post(
            self, url: str, payload: Any, params: dict[str, Any] | None = None
        ) -> dict[str, Any]:
            self.posts.append((url, payload, params))
            return self.response

        async def _switch_status(self) -> dict[str, Any]:
            if isinstance(self.switch_status, Exception):
                raise self.switch_status
            return self.switch_status

        async def get_composite_info(self) -> dict[str, Any]:
            if isinstance(self.composite, Exception):
                raise self.composite
            return self.composite

    class GatewayListClient(client.Client):
        def __init__(self) -> None:
            self.url_base = client.DEFAULT_URL_BASE
            self.posts: list[tuple[str, Any, dict[str, Any] | None]] = []

        async def _post(
            self, url: str, payload: Any, params: dict[str, Any] | None = None
        ) -> dict[str, Any]:
            self.posts.append((url, payload, params))
            return {"result": {"list": []}}

    gateway_list = GatewayListClient()
    await gateway_list.get_gateway_tou_list()
    assert gateway_list.posts[-1][1] is None
    assert gateway_list.posts[-1][2] == {"showType": 1}

    fake = FakeClient()
    fake.tou_data = {
        "currendId": "2202",
        "list": [
            {"id": "1101", "workMode": "1", "soc": "11"},
            {"id": "2202", "workMode": "2", "soc": "35.4"},
            {"id": "3303", "workMode": "3", "soc": 98},
        ],
    }
    status = await fake.get_mode_status()
    assert status.mode_key == client.MODE_SELF_CONSUMPTION
    assert status.current_mode_id == 2202
    assert status.time_of_use_reserve == 11
    assert status.self_consumption_reserve == 35
    assert status.emergency_backup_reserve == 98

    fake.tou_data = {
        "currendId": "2202",
        "list": [
            {"id": "1101", "workMode": "1", "details": {"reserveSoc": "30"}},
            {"id": "2202", "workMode": "2", "minSoc": "30"},
            {"id": "3303", "workMode": "3", "maxSoc": "100"},
        ],
    }
    status = await fake.get_mode_status()
    assert status.time_of_use_reserve == 30
    assert status.self_consumption_reserve == 30
    assert status.emergency_backup_reserve == 100

    fake.tou_data = {
        "currendId": None,
        "list": [{"id": "1101", "workMode": "1", "soc": "12"}],
    }
    fake.switch_status = {
        "touMinSoc": "13",
        "selfMinSoc": "27.5",
        "backupMaxSoc": "97",
        "runingMode": "3",
    }
    fake.composite = {}
    status = await fake.get_mode_status()
    assert status.mode_key == client.MODE_EMERGENCY_BACKUP
    assert status.time_of_use_reserve == 12
    assert status.self_consumption_reserve is None
    assert status.emergency_backup_reserve is None

    fake.tou_data = {
        "currendId": "2202",
        "stromEn": 0,
        "touSendStatus": 0,
        "stopMode": 0,
        "list": [
            {"id": "4567", "workMode": "1", "oldIndex": 8, "electricityType": 3, "soc": 15},
            {"id": "2202", "workMode": "2", "soc": 20},
            {"id": "3303", "workMode": "3", "soc": 100},
            {"id": "7707", "workMode": 7, "name": "Energy Optimizer"},
        ],
    }
    status = await fake.get_mode_status()
    assert status.profiles == {
        4567: client.MODE_TIME_OF_USE,
        2202: client.MODE_SELF_CONSUMPTION,
        3303: client.MODE_EMERGENCY_BACKUP,
        7707: client.MODE_SMART_ENERGY_DISPATCH,
    }
    assert status.storm_hedge_enabled is False
    assert status.tou_send_status == 0

    await fake.set_mode(client.Mode.time_of_use(soc=44))
    url, body, params = fake.posts[-1]
    assert url.endswith("tou/updateTouModeV2")
    assert body is None
    assert params == {
        "currendId": 4567,
        "workMode": 1,
        "oldIndex": 8,
        "electricityType": 3,
        "soc": 44,
        "stromEn": 0,  # the user's setting, not forced on
    }

    await fake.set_mode(client.Mode.self_consumption(soc=25))
    params = fake.posts[-1][2]
    assert params["oldIndex"] == 2  # per-mode default when the profile omits it
    assert params["electricityType"] == 1

    await fake.set_mode(client.Mode.emergency_backup(soc=100))
    params = fake.posts[-1][2]
    assert params["backupForeverFlag"] == 1
    assert "soc" not in params and "stromEn" not in params

    fake.tou_data = {
        "list": [
            {"id": "1", "workMode": "1", "name": "Default"},
            {"id": "2", "workMode": "1", "name": "Tariff"},
        ]
    }
    fake.storm_settings = {"enableStorm": 1}
    await fake.set_mode(client.Mode.time_of_use(soc=10))
    params = fake.posts[-1][2]
    assert params["currendId"] == 2
    assert params["stromEn"] == 1

    fake.storm_settings = {}
    posts = len(fake.posts)
    try:
        await fake.set_mode(client.Mode.time_of_use(soc=10))
    except client.CommandRejectedException:
        pass
    else:
        raise AssertionError("unknown Storm Hedge setting must not be guessed")
    assert len(fake.posts) == posts

    fake.tou_data = {"stromEn": 1, "list": []}
    try:
        await fake.set_mode(client.Mode.time_of_use(soc=10))
    except client.CommandRejectedException:
        pass
    else:
        raise AssertionError("missing profile must not fall back to static ids")

    fake.tou_data = {"stromEn": 1, "list": [{"id": "9", "workMode": "2"}]}
    fake.response = {"code": 500, "message": "nope"}
    try:
        await fake.set_mode(client.Mode.self_consumption(soc=10))
    except client.CommandRejectedException:
        pass
    else:
        raise AssertionError("rejected mode change must raise")
    fake.response = {"code": 176}
    await fake.set_mode(client.Mode.self_consumption(soc=10))
    fake.response = {"code": 200}

    fake.tou_data = {
        "currendId": "2202",
        "list": [
            {"id": "4567", "workMode": 1, "electricityType": 3, "minSoc": 5, "maxSoc": 100},
            {"id": "2202", "workMode": 2, "editSocFlag": False},
        ],
    }
    await fake.set_reserve(1, 30)
    url, body, params = fake.posts[-1]
    assert url.endswith("tou/updateSocV2")
    assert body is None
    assert params == {"workMode": 1, "electricityType": 3, "soc": 30}
    for args, error in (
        ((1, 4), ValueError),
        ((2, 30), client.CommandRejectedException),
        ((3, 30), client.CommandRejectedException),
    ):
        posts = len(fake.posts)
        try:
            await fake.set_reserve(*args)
        except error:
            pass
        else:
            raise AssertionError(f"set_reserve{args} should raise {error.__name__}")
        assert len(fake.posts) == posts
    fake.response = {"code": 400, "message": "out of range"}
    try:
        await fake.set_reserve(1, 30)
    except client.CommandRejectedException:
        pass
    else:
        raise AssertionError("rejected reserve change must raise")
    fake.response = {"code": 200}

    await fake.set_storm_hedge(False)
    url, body, params = fake.posts[-1]
    assert url.endswith("weather/switchStorm")
    assert body == '{"equipNo": "gateway-1", "stormEn": 0}'

    coordinator = load_coordinator_module(client)
    coord = object.__new__(coordinator.FranklinWHCoordinator)
    coord.data = coordinator.FranklinWHData(
        stats=object(),
        mode_status=client.ModeStatus(
            mode_key=client.MODE_SELF_CONSUMPTION,
            mode_name="Self-Consumption",
            current_mode_id=2202,
            time_of_use_reserve=12,
            self_consumption_reserve=28,
            emergency_backup_reserve=97,
        ),
    )
    class ReserveClient:
        def __init__(self) -> None:
            self.set_modes: list[Any] = []

        async def get_mode_status(self) -> Any:
            return client.ModeStatus(
                mode_key=client.MODE_SELF_CONSUMPTION,
                mode_name="Self-Consumption",
                current_mode_id=2202,
                time_of_use_reserve=None,
                self_consumption_reserve=None,
                emergency_backup_reserve=None,
            )

        async def set_mode(self, mode: Any) -> None:
            self.set_modes.append(mode)

    assert coord.data.storm_hedge_active is None
    assert coord.data.running_mode_key is None
    coord.data = coord.data.replace(running_mode_id=2202)
    assert coord.data.storm_hedge_active is False
    assert coord.data.running_mode_key is None  # profiles unknown
    coord.data = coord.data.replace(
        mode_status=client.ModeStatus(
            mode_key=client.MODE_SELF_CONSUMPTION,
            mode_name="Self-Consumption",
            current_mode_id=2202,
            time_of_use_reserve=12,
            self_consumption_reserve=28,
            emergency_backup_reserve=97,
            profiles={1101: client.MODE_TIME_OF_USE, 2202: client.MODE_SELF_CONSUMPTION},
        )
    )
    assert coord.data.running_mode_key == client.MODE_SELF_CONSUMPTION

    reserve_client = ReserveClient()
    coord.client = reserve_client

    async def refresh() -> None:
        raise AssertionError("refresh should not run without API reserve values")

    coord.async_request_refresh = refresh
    try:
        await coord.async_set_operation_mode("self_use")
    except RuntimeError:
        pass
    else:
        raise AssertionError("mode change should fail without API reserve values")
    assert reserve_client.set_modes == []

    coordinator.MODE_CONFIRM_DELAY = 0
    profiles = {1101: client.MODE_TIME_OF_USE, 2202: client.MODE_SELF_CONSUMPTION}

    class SwitchClient:
        def __init__(self, running: list[Any], error: Exception | None = None) -> None:
            self.running = running
            self.error = error
            self.set_modes: list[Any] = []

        async def get_mode_status(self) -> Any:
            return client.ModeStatus(
                mode_key=client.MODE_SELF_CONSUMPTION,
                mode_name="Self-Consumption",
                current_mode_id=2202,
                time_of_use_reserve=15,
                self_consumption_reserve=20,
                emergency_backup_reserve=100,
                profiles=profiles,
            )

        async def get_running_mode_id(self) -> int | None:
            return self.running.pop(0) if len(self.running) > 1 else self.running[0]

        async def set_mode(self, mode: Any) -> None:
            self.set_modes.append(mode)
            if self.error:
                raise self.error

    refreshes: list[bool] = []

    async def count_refresh() -> None:
        refreshes.append(True)

    coord.async_request_refresh = count_refresh

    coord.client = SwitchClient([2202, 2202, 1101])
    await coord.async_set_operation_mode("time_of_use")
    assert coord.client.set_modes[0].soc == 15

    coord.client = SwitchClient([2202])
    try:
        await coord.async_set_operation_mode("time_of_use")
    except coordinator.HomeAssistantError:
        pass
    else:
        raise AssertionError("an unapplied mode change must be reported")

    coord.client = SwitchClient([None])
    await coord.async_set_operation_mode("time_of_use")  # unconfirmable, not failed

    timeout = client.DeviceTimeoutException("slow")
    coord.client = SwitchClient([1101], error=timeout)
    await coord.async_set_operation_mode("time_of_use")
    coord.client = SwitchClient([2202], error=timeout)
    try:
        await coord.async_set_operation_mode("time_of_use")
    except client.DeviceTimeoutException:
        pass
    else:
        raise AssertionError("an unconfirmed timeout must still fail")

    coord.data = coord.data.replace(running_mode_id=client.STORM_HEDGE_MODE_ID)
    assert coord.data.storm_hedge_active is True
    assert coord.data.running_mode_key == client.MODE_STORM_HEDGE
    coord.client = SwitchClient([client.STORM_HEDGE_MODE_ID])
    try:
        await coord.async_set_operation_mode("time_of_use")
    except coordinator.HomeAssistantError:
        pass
    else:
        raise AssertionError("mode changes must be refused during Storm Hedge")
    assert coord.client.set_modes == []

    class ReserveOnlyClient:
        def __init__(self, stored: list[int | None]) -> None:
            self.stored = stored
            self.reserves: list[tuple[int, int]] = []

        async def get_mode_status(self) -> Any:
            tou = self.stored.pop(0) if len(self.stored) > 1 else self.stored[0]
            return client.ModeStatus(
                mode_key=client.MODE_TIME_OF_USE,
                mode_name="Time of Use (TOU)",
                current_mode_id=1101,
                time_of_use_reserve=tou,
                self_consumption_reserve=tou,
                emergency_backup_reserve=100,
            )

        async def get_mode(self) -> Any:
            return (client.MODE_TIME_OF_USE, 20)

        async def set_reserve(self, work_mode: int, soc: int) -> None:
            self.reserves.append((work_mode, soc))

        async def set_mode(self, mode: Any) -> None:
            raise AssertionError("a reserve change must not switch modes")

    # Allowed during Storm Hedge: it changes no mode.
    coord.client = ReserveOnlyClient([20, 30])
    await coord.async_set_mode_reserve("self_use", 30)
    assert coord.client.reserves == [(2, 30)]
    assert coord.data.mode_status.self_consumption_reserve == 30

    coord.client = ReserveOnlyClient([30])
    await coord.async_set_battery_reserve(30)
    assert coord.client.reserves == [(1, 30)]

    coord.client = ReserveOnlyClient([20])
    try:
        await coord.async_set_mode_reserve("time_of_use", 30)
    except coordinator.HomeAssistantError:
        pass
    else:
        raise AssertionError("an unstored reserve must be reported")

    class StormClient:
        def __init__(self) -> None:
            self.calls = 0

        async def get_progressing_storms(self) -> list[Any]:
            self.calls += 1
            return [client.StormEvent(1, "Severe", "2026-02-18 10:00:00", 600)]

    storm_client = StormClient()
    coord.client = storm_client
    coord._storms_fetched_at = None
    enabled = client.ModeStatus(None, None, None, None, None, None, storm_hedge_enabled=True)
    disabled = client.ModeStatus(None, None, None, None, None, None, storm_hedge_enabled=False)
    assert await coord._fetch_storms(2202, disabled) == []
    assert storm_client.calls == 0
    storms = await coord._fetch_storms(2202, enabled)
    assert storm_client.calls == 1 and storms[0].severity == "Severe"
    coord.data = coord.data.replace(storms=storms)
    await coord._fetch_storms(2202, enabled)
    assert storm_client.calls == 1  # throttled while idle
    await coord._fetch_storms(client.STORM_HEDGE_MODE_ID, enabled)
    assert storm_client.calls == 2  # every poll while active

    class StatusClient(client.Client):
        def __init__(self, data: dict[str, Any]) -> None:
            self.data = data

        async def _status(self) -> dict[str, Any]:
            return self.data

    assert await StatusClient({"mode": "6"}).get_running_mode_id() == 6
    assert await StatusClient({}).get_running_mode_id() is None


if __name__ == "__main__":
    asyncio.run(main())
