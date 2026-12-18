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
    client = _load_module(
        f"{CLIENT_PACKAGE}.client", COMPONENT / "franklinwh" / "client.py"
    )
    client.local = _load_module(
        f"{CLIENT_PACKAGE}.local", COMPONENT / "franklinwh" / "local.py"
    )
    return client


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
    sys.modules[f"{COORD_PACKAGE}.franklinwh.local"] = client.local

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
    coord.direct_connect = None
    coord.modbus = None
    coord._cloud_interval = 60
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
    coord._storms_active = False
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


    await local_checks(client, coordinator)


# Replies captured from a real aGate (firmware V10R10B91D00, 3 aPowers), serials replaced.
POWER_FLOW = {
    "opt": 0, "result": 0, "reason": 0, "mode": 133476, "run_status": 2,
    "name": "Self-Consumption", "elecnet_state": 0,
    "fhpSn": ["AP1", "AP2", "AP3"], "fhpPower": [0.62, 0.62, 0.62],
    "fhpSoc": [96.6, 96.7, 96.7], "p_uti": -8, "p_sun": -6, "p_gen": 0,
    "p_fhp": 1858, "p_load": 1845, "kwh_uti_in": 19.07, "kwh_uti_out": 9.79,
    "kwh_sun": 27.44, "kwh_gen": 0, "kwh_fhp_di": 1.07, "kwh_fhp_chg": 0,
    "kwh_load": 37.78, "soc": 96.49, "t_amb": 218, "pro_load": [0, 1, 0],
    "genStat": 0, "offgridreason": 0,
}
MODE_LIST = {
    "current_id": 133476, "result": 0, "opt": 1,
    "list": [
        {"id": 85273, "name": "Residential Service", "electricity_type": 2,
         "reserved_soc": 60, "scheduling_type": 1},
        {"id": 133476, "name": "Self-Consumption", "electricity_type": 1,
         "reserved_soc": 55, "scheduling_type": 2},
        {"id": 45359, "name": "Emergency Backup", "electricity_type": 1,
         "reserved_soc": 100, "scheduling_type": 3},
    ],
}
GRID = {"opt": 0, "gridLineVol": 2411, "gridFreq": 59.95, "result": 0, "reason": 0}
OFFGRID = {"opt": 0, "result": 0, "reason": 0, "offgridState": 0, "offgridSet": 0, "offgridSoc": 5}
METER = {"SW1ExpPower": 12, "SW2ExpPower": 0, "CarSWPower": 0, "SW1ExpEnergy": 1686,
         "SW2ExpEnergy": 2038, "CarSWExpEnergy": 17056, "CarSWImpEnergy": 379}
CIRCUITS = {
    "opt": 0, "result": 0, "reason": 0, "SwMerge": 0,
    **{f"Sw{i}{k}": v for i in (1, 2, 3) for k, v in
       (("Name", f"Circuits {i}"), ("MsgType", 0), ("Mode", 0), ("ProLoad", 0))},
}


class FakeAgate:
    """A Direct Connect server answering from canned blocks; records writes."""

    def __init__(self, local: types.ModuleType, serial: str = "SERIAL123") -> None:
        self.local = local
        self.serial = serial
        self.blocks = {
            1301: dict(POWER_FLOW), 1409: dict(CIRCUITS), 1411: dict(METER),
            1707: dict(GRID), 1723: dict(OFFGRID), 1725: dict(MODE_LIST),
        }
        self.writes: list[tuple[int, dict[str, Any]]] = []
        self.equip_nos: list[str] = []
        self.apply_writes = True

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        buf = b""
        while (frame := self.local.decode_frame(buf)) is None:
            buf += await reader.read(4096)
        cmd, data = frame["cmdType"], frame["dataArea"]
        self.equip_nos.append(frame["equipNo"])
        if cmd == 1101:
            reply = {"opt": 0, "result": 1, "reason": -2, "IBG_SN": self.serial, "IBG_VER": "TEST"}
        elif data.get("opt") in (1, 3) and cmd != 1725:
            self.writes.append((cmd, data))
            if self.apply_writes and cmd == 1727:
                self.blocks[1301]["mode"] = data["current_id"]
                self.blocks[1725]["current_id"] = data["current_id"]
            elif self.apply_writes:
                self.blocks[cmd].update({k: v for k, v in data.items() if k != "opt"})
            reply = {"opt": data["opt"], "result": 0, "reason": 0}
        elif cmd in self.blocks:
            reply = self.blocks[cmd]
        else:
            reply = {"result": 1}
        writer.write(self.local.encode_frame(cmd + 1, self.serial, reply, frame["snno"]))
        await writer.drain()
        writer.close()


async def local_checks(client: types.ModuleType, coordinator: types.ModuleType) -> None:
    local = client.local

    assert local._seed("00000000") == 0xA5
    frame = local.encode_frame(1301, "SERIAL123", {"opt": 0, "name": "Ünïcode"}, 7)
    assert frame.startswith(b'{"cmdType":1301,"equipNo":"SERIAL123",')
    assert b'"opt"' not in frame  # obfuscated
    decoded = local.decode_frame(frame)
    assert decoded["dataArea"] == {"opt": 0, "name": "Ünïcode"} and decoded["snno"] == 7
    assert local.decode_frame(frame[:-3]) is None

    stats = local.stats_from_local(POWER_FLOW, METER, GRID, OFFGRID, None)
    cur, tot = stats.current, stats.totals
    assert abs(cur.battery_use - 1.858) < 1e-9 and abs(cur.grid_use + 0.008) < 1e-9
    assert cur.home_load == 1.845 and cur.switch_1_load == 12
    assert cur.running_mode_id == 133476 and cur.grid_status == client.GridStatus.NORMAL
    assert cur.apower_power_by_sn == {"AP1": 0.62, "AP2": 0.62, "AP3": 0.62}
    assert cur.apower_soc_by_sn["AP2"] == 96.7
    assert tot.ambient_temperature == 21.8 and tot.grid_import == 19.07
    assert tot.switch_1_use == 1686 and tot.solar_to_home is None
    cloud_totals = client.Totals(*([0.0] * 11 + [17.64] + [0.0] * 8))
    assert local.stats_from_local(POWER_FLOW, None, None, None, cloud_totals).totals.solar_to_home == 17.64
    assert local.stats_from_local({**POWER_FLOW, "mode": 0}, None, None, None, None).current.running_mode_id is None

    status = client.GridStatus
    assert local.grid_status_from_local(POWER_FLOW, GRID, {"offgridSet": 1}) == status.OFF
    assert local.grid_status_from_local(POWER_FLOW, {"gridLineVol": 12}, OFFGRID) == status.DOWN
    assert local.grid_status_from_local({"elecnet_state": 1}, None, None) == status.DOWN
    assert local.grid_status_from_local(POWER_FLOW, None, None) == status.NORMAL

    cloud_ms = client.ModeStatus(None, None, None, None, None, None, storm_hedge_enabled=True)
    ms = local.mode_status_from_local(MODE_LIST, cloud_ms)
    assert ms.mode_key == client.MODE_SELF_CONSUMPTION and ms.current_mode_id == 133476
    assert (ms.time_of_use_reserve, ms.self_consumption_reserve, ms.emergency_backup_reserve) == (60, 55, 100)
    assert ms.profiles[45359] == client.MODE_EMERGENCY_BACKUP and ms.storm_hedge_enabled is True
    two_tou = {"current_id": 1, "list": [
        {"id": 1, "scheduling_type": 2}, {"id": 5, "name": "Default", "scheduling_type": 1},
        {"id": 6, "name": "Tariff", "scheduling_type": 1}]}
    assert local.select_local_profile(two_tou, 1) == 6
    assert local.select_local_profile(two_tou, 3) is None

    snap = local.ModbusSnapshot(soc=96.0, grid_kw=0.02, battery_kw=1.8, home_kw=None,
                                solar_kw=0.0, work_mode=2, reserve=60)
    merged = local.stats_from_modbus(snap, stats)
    assert merged.current.battery_use == 1.8 and merged.current.home_load == 1.845
    assert merged.totals is stats.totals

    # SunSpec decoding, from registers read off the same aGate (map at base 0).
    regs = {0: [0x5375, 0x6E53], 2: [1, 66], 70: [701, 153], 225: [713, 7],
            234: [714, 43], 279: [0xFFFF, 0]}
    m701 = [0] * 117
    m701[10], m701[116] = 18, 0
    m713 = [713, 7, 45000, 43421, 960, 979, 0, 0, 0xFFFF]
    m714 = [0] * 18
    m714[6] = 1900
    vendor = [1, 0, 0, 0, 0, 0, 1900, 2, 60]
    blocks = {(70, 117): m701, (225, 9): m713, (234, 18): m714, (local.VENDOR_BASE, 9): vendor}

    class FakeSunSpec(local.SunSpecClient):
        async def read_many(self, ranges):
            out = []
            for addr, count in ranges:
                if count == 2 and addr in regs:
                    out.append(regs[addr])
                else:
                    out.append(blocks.get((addr, count)))
            return out

    sunspec = FakeSunSpec("unused")
    snap = await sunspec.snapshot()
    assert sunspec.models == {1: 2, 701: 70, 713: 225, 714: 234}  # found at base 0
    assert (snap.soc, snap.grid_kw, snap.battery_kw, snap.home_kw) == (96.0, 0.018, 1.9, 1.9)
    assert (snap.work_mode, snap.reserve, snap.solar_kw) == (2, 60, 0.0)

    # Direct Connect over a real socket.
    agate = FakeAgate(local)
    server = await asyncio.start_server(agate.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        dc = local.DirectConnectClient("127.0.0.1", "serial123", port=port)
        assert (await dc.power_flow())["p_fhp"] == 1858
        assert agate.equip_nos == ["00000000", "SERIAL123"]
        assert dc.firmware == "TEST"

        wrong = local.DirectConnectClient("127.0.0.1", "OTHER", port=port)
        try:
            await wrong.power_flow()
        except local.DirectConnectError as err:
            assert "is not gateway" in str(err)
        else:
            raise AssertionError("must refuse a different gateway")

        await dc.set_smart_circuits((None, True, None))
        cmd, written = agate.writes[-1]
        assert cmd == 1409 and written["Sw2Mode"] == 1 and written["Sw2ProLoad"] == 0
        assert written["Sw2MsgType"] == 1 and written["Sw1MsgType"] == 0
        assert written["Sw1Name"] == "Circuits 1"  # whole block written back

        agate.blocks[1409]["SwMerge"] = 1
        try:
            await dc.set_smart_circuits((True, None, None))
        except ValueError:
            pass
        else:
            raise AssertionError("merged circuits must switch together")
        agate.blocks[1409]["SwMerge"] = 0

        agate.apply_writes = False
        try:
            await dc.set_smart_circuits((None, None, True))
        except local.DirectConnectError:
            pass
        else:
            raise AssertionError("an unapplied circuit change must raise")
        try:
            await dc.set_offgrid(True)
        except local.DirectConnectError:
            pass
        else:
            raise AssertionError("an unapplied off-grid change must raise")
        agate.apply_writes = True
        await dc.set_offgrid(True)
        assert agate.writes[-1] == (1723, {"opt": 1, "offgridSet": 1, "offgridSoc": 5})
        agate.blocks[1723]["offgridSet"] = 0

        # Coordinator: local polling, fallbacks, and local-first writes.
        coordinator.MODE_CONFIRM_DELAY = 0
        coord = object.__new__(coordinator.FranklinWHCoordinator)
        coord.direct_connect = dc
        coord.modbus = None
        coord.data = None
        coord._cloud_interval = 60
        coord._cloud_data = None
        coord._cloud_fetched_at = None
        coord._storms_fetched_at = None
        coord._storms_active = False

        cloud_calls: list[str] = []
        cloud_data = coordinator.FranklinWHData(
            stats=client.Stats(stats.current, cloud_totals),
            apowers_info=[client.ApowerInfo("AP1", 10.0, 15.0, 0, 7.5, 50.0)],
            mode_status=client.ModeStatus(None, None, None, None, None, None,
                                          storm_hedge_enabled=False, tou_send_status=0),
            benefit_info=client.BenefitInfo(1.5, "USD"),
        )

        async def fetch_cloud():
            cloud_calls.append("cloud")
            if isinstance(cloud_result[0], Exception):
                raise cloud_result[0]
            return cloud_result[0]

        cloud_result: list[Any] = [cloud_data]
        coord._fetch_cloud = fetch_cloud

        data = await coord._update_local()
        assert data.source == "direct_connect" and cloud_calls == ["cloud"]
        assert data.stats.totals.solar_to_home == 17.64  # from the cloud
        assert data.mode_status.self_consumption_reserve == 55  # from Direct Connect
        assert data.mode_status.storm_hedge_enabled is False  # from the cloud
        assert data.switch_state == (False, True, False)
        assert data.benefit_info.savings_today == 1.5
        apower = data.apowers_info[0]
        assert apower.soc == 96.6 and apower.current_power == 0.62
        assert abs(apower.remaining_power - 14.49) < 1e-9
        assert cloud_data.apowers_info[0].soc == 50.0  # cloud copy untouched
        coord.data = data

        await coord._update_local()
        assert cloud_calls == ["cloud"]  # not due yet

        coord._cloud_fetched_at -= 61
        cloud_result[0] = RuntimeError("cloud down")
        data = await coord._update_local()
        assert data.source == "direct_connect" and len(cloud_calls) == 2
        await coord._update_local()
        assert len(cloud_calls) == 2  # backs off after a failure

        coord.direct_connect = local.DirectConnectClient("127.0.0.1", "serial123", port=1, timeout=1)

        class FakeModbus:
            async def snapshot(self):
                return snap

        coord.modbus = FakeModbus()
        data = await coord._update_local()
        assert data.source == "modbus" and data.stats.current.battery_use == 1.9
        assert data.stats.totals.grid_import == 19.07  # kept from the last local read

        coord.modbus = None
        try:
            await coord._update_local()
        except RuntimeError:
            pass
        else:
            raise AssertionError("with no local path and no cloud the update must fail")
        cloud_result[0] = cloud_data
        data = await coord._update_local()
        assert data.source == "cloud"

        coord.direct_connect = dc
        coord.data = await coord._update_local()

        class NoCloud:
            def __getattr__(self, name):
                raise AssertionError(f"cloud {name} used for a local write")

        refreshes: list[bool] = []

        async def refresh():
            refreshes.append(True)

        coord.client = NoCloud()
        coord.async_request_refresh = refresh

        await coord.async_set_operation_mode("time_of_use")
        assert agate.writes[-1] == (1727, {"opt": 3, "current_id": 85273})
        await coord.async_set_switch_state((True, None, None))
        assert agate.writes[-1][1]["Sw1Mode"] == 1
        await coord.async_set_grid_status(client.GridStatus.OFF)
        assert agate.writes[-1][0] == 1723

        class CloudModes:
            def __init__(self):
                self.set_modes = []

            async def get_mode_status(self):
                return client.ModeStatus(
                    client.MODE_TIME_OF_USE, None, 85273, 60, 55, 100,
                    profiles={85273: client.MODE_TIME_OF_USE, 133476: client.MODE_SELF_CONSUMPTION},
                )

            async def get_running_mode_id(self):
                return 133476 if self.set_modes else 85273

            async def set_mode(self, mode):
                self.set_modes.append(mode)
                agate.blocks[1301]["mode"] = 133476  # the cloud's change reaches the aGate

        agate.apply_writes = False  # the aGate acknowledges but never switches
        coord.client = CloudModes()
        await coord.async_set_operation_mode("self_use")
        assert agate.writes[-1] == (1727, {"opt": 3, "current_id": 133476})
        assert coord.client.set_modes[0].workMode == 2  # fell back to the cloud
    server.close()


if __name__ == "__main__":
    asyncio.run(main())
