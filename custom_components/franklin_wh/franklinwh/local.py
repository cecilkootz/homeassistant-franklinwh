"""Local access to the aGate: Direct Connect (TCP 9000) and SunSpec Modbus (TCP 502).

Direct Connect is the app's own undocumented local channel. Frames share the
cloud sendMqtt envelope; everything after `{"cmdType":N,"equipNo":"X",` is
obfuscated with c[i] = p[i] + seed + i, where seed derives from equipNo. Each
request opens its own connection; the reply's cmdType is the request's + 1.

Protocol facts from david2069/franklinwh-direct-connect-api, npds188/
homeassistant-franklinwh-local and voidstarr/franklinwh_local (all MIT).

Modbus is used read-only (function 3). Neither port has authentication.
"""

from __future__ import annotations

import asyncio
import dataclasses
from dataclasses import dataclass
import json
import struct
import time
from typing import Any
import zlib

from .client import (
    MODE_LABELS,
    WORK_MODE_MAP,
    Current,
    GridStatus,
    ModeStatus,
    Stats,
    Totals,
)

DIRECT_CONNECT_PORT = 9000
MODBUS_PORT = 502
LOGIN_EQUIP_NO = "00000000"

# 1301 reports 0 for the programme while the aGate starts up.
STARTUP_MODE_ID = 0

# Grid line voltage below this means the grid is down.
GRID_DOWN_VOLTS = 50.0


class LocalError(Exception):
    """A local request failed or the reply was unusable."""


class DirectConnectError(LocalError):
    """Direct Connect failed."""


class ModbusError(LocalError):
    """Modbus failed."""


def _seed(equip_no: str) -> int:
    return (sum(equip_no.encode()) + len(equip_no) + 29) & 0xFF


def encode_frame(cmd: int, equip_no: str, data: dict[str, Any], snno: int) -> bytes:
    """Build an obfuscated Direct Connect request frame."""
    raw = json.dumps(data, separators=(",", ":"))
    blob = raw.encode()
    header = f'{{"cmdType":{cmd},"equipNo":"{equip_no}",'.encode()
    # The CRC covers dataArea's exact bytes, so splice it in rather than re-serialize.
    tail = json.dumps(
        {
            "type": 0,
            "timeStamp": int(time.time()),
            "snno": snno,
            "len": len(blob),
            "crc": f"{zlib.crc32(blob):08X}",
            "dataArea": "DATA",
        },
        separators=(",", ":"),
    )[1:].replace('"DATA"', raw)
    seed = _seed(equip_no)
    return header + bytes((b + seed + i) & 0xFF for i, b in enumerate(tail.encode()))


def decode_frame(buf: bytes) -> dict[str, Any] | None:
    """Decode one frame, or return None until buf holds a complete one."""
    first = buf.find(b",")
    second = buf.find(b",", first + 1) if first >= 0 else -1
    if second < 0 or len(buf) <= second + 1:
        return None
    body = buf[second + 1 :]
    # The first plaintext byte is always '"', which gives the seed without the serial.
    seed = (body[0] - 0x22) & 0xFF
    plain = bytes((b - seed - i) & 0xFF for i, b in enumerate(body))
    text = buf[: second + 1].decode(errors="replace") + plain.decode(errors="replace")
    try:
        obj, _ = json.JSONDecoder().raw_decode(text)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


class DirectConnectClient:
    """Serialised Direct Connect requests to one aGate."""

    def __init__(
        self,
        host: str,
        gateway_id: str | None = None,
        port: int = DIRECT_CONNECT_PORT,
        timeout: float = 8.0,
    ) -> None:
        """Initialize; gateway_id guards against talking to the wrong aGate."""
        self.host = host
        self.port = port
        self.timeout = timeout
        self.expected_serial = gateway_id
        self.equip_no: str | None = None
        self.firmware: str | None = None
        self._snno = 0
        self._lock = asyncio.Lock()
        # Read-modify-write sequences must not interleave.
        self.write_lock = asyncio.Lock()

    async def _exchange(self, frame: bytes) -> dict[str, Any]:
        reader, writer = await asyncio.open_connection(self.host, self.port)
        try:
            writer.write(frame)
            await writer.drain()
            buf = b""
            while True:
                chunk = await reader.read(65536)
                if not chunk:
                    raise DirectConnectError("connection closed before a full reply")
                buf += chunk
                if (obj := decode_frame(buf)) is not None:
                    return obj
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def request(
        self, cmd: int, data: dict[str, Any] | None = None, *, allow_error_result: bool = False
    ) -> dict[str, Any]:
        """Send one request and return the reply's dataArea."""
        if self.equip_no is None and cmd != 1101:
            await self.identify()
        equip_no = self.equip_no or LOGIN_EQUIP_NO
        async with self._lock:
            self._snno = self._snno % 65535 + 1
            frame = encode_frame(cmd, equip_no, data or {"opt": 0}, self._snno)
            try:
                reply = await asyncio.wait_for(self._exchange(frame), self.timeout)
            except (OSError, TimeoutError) as err:
                raise DirectConnectError(f"cmd {cmd}: {type(err).__name__} {err}") from err
        area = reply.get("dataArea")
        if reply.get("cmdType") != cmd + 1 or not isinstance(area, dict):
            raise DirectConnectError(f"cmd {cmd}: rejected (reply cmdType {reply.get('cmdType')})")
        if not allow_error_result and area.get("result") not in (0, None):
            raise DirectConnectError(
                f"cmd {cmd}: result {area.get('result')}, reason {area.get('reason')}"
            )
        return area

    async def identify(self) -> dict[str, Any]:
        """Log in (1101) and learn the gateway serial."""
        # 1101 answers result 1 while carrying the full manifest.
        info = await self.request(1101, {"opt": 0}, allow_error_result=True)
        serial = info.get("IBG_SN")
        if not serial:
            raise DirectConnectError("aGate did not report its serial number")
        if self.expected_serial and str(serial).lower() != self.expected_serial.lower():
            raise DirectConnectError(
                f"the aGate at {self.host} is not gateway {self.expected_serial}"
            )
        self.equip_no = serial
        self.firmware = info.get("IBG_VER")
        return info

    async def power_flow(self) -> dict[str, Any]:
        """Live power, daily energy, SoC and the running programme (1301)."""
        return await self.request(1301)

    async def mode_list(self) -> dict[str, Any]:
        """Mode profiles with reserves, and the selected one (1725)."""
        return await self.request(1725, {"opt": 1})

    async def grid_info(self) -> dict[str, Any]:
        """Grid voltage, frequency and relays (1707)."""
        return await self.request(1707)

    async def offgrid(self) -> dict[str, Any]:
        """Off-grid setting (1723)."""
        return await self.request(1723)

    async def smart_circuits(self) -> dict[str, Any]:
        """Smart circuit configuration (1409)."""
        return await self.request(1409)

    async def circuit_meter(self) -> dict[str, Any]:
        """Smart circuit and V2L metering (1411)."""
        return await self.request(1411)

    async def set_mode(self, profile_id: int) -> None:
        """Activate a mode profile (1727, opt 3), as the app does."""
        await self.request(1727, {"opt": 3, "current_id": int(profile_id)})

    async def set_offgrid(self, off_grid: bool, soc: int | None = None) -> None:
        """Disconnect from or reconnect to the grid (1723, opt 1)."""
        async with self.write_lock:
            current = await self.offgrid()
            await self.request(
                1723,
                {
                    "opt": 1,
                    "offgridSet": int(off_grid),
                    "offgridSoc": soc if soc is not None else current.get("offgridSoc", 5),
                },
            )
            if (await self.offgrid()).get("offgridSet") != int(off_grid):
                raise DirectConnectError("off-grid change was not applied")

    async def set_smart_circuits(self, state: tuple[bool | None, ...]) -> None:
        """Switch smart circuits by full-block read-modify-write (1409, opt 1).

        The aGate takes the whole block as the new configuration, so a block
        missing any circuit's fields is refused rather than written back short.
        """
        async with self.write_lock:
            block = {
                k: v
                for k, v in (await self.smart_circuits()).items()
                if k not in ("opt", "result", "reason")
            }
            if "SwMerge" not in block:
                raise DirectConnectError("smart circuit block incomplete; not writing")
            if block["SwMerge"] == 1 and state[0] != state[1]:
                raise ValueError("Smart circuits 1 and 2 are merged and must be switched together")
            targets = {i + 1: on for i, on in enumerate(state) if on is not None}
            for i in (1, 2, 3):
                fields = [k for k in block if k.startswith(f"Sw{i}")]
                if (fields or i in targets) and not {
                    f"Sw{i}Mode",
                    f"Sw{i}ProLoad",
                    f"Sw{i}MsgType",
                } <= set(block):
                    raise DirectConnectError(f"smart circuit {i} block incomplete; not writing")
                if f"Sw{i}MsgType" in block:
                    block[f"Sw{i}MsgType"] = 0
            for i, on in targets.items():
                block[f"Sw{i}MsgType"] = 1
                block[f"Sw{i}Mode"] = int(on)
                block[f"Sw{i}ProLoad"] = int(on) ^ 1
            await self.request(1409, {"opt": 1, **block})
            after = await self.smart_circuits()
            if any(after.get(f"Sw{i}Mode") != int(on) for i, on in targets.items()):
                raise DirectConnectError("smart circuit change was not applied")


# SunSpec point offsets from each model's start, per the official model definitions.
M701 = {"W": 10, "W_SF": 116}
M713 = {"SoC": 4, "Pct_SF": 8}
M714 = {"DCW": 6, "DCW_SF": 17}
M502 = {"W_SF": 4, "OutPw": 23}
# FranklinWH registers outside the SunSpec chain: 15502 solar W, 15506 home W,
# 15507 mode, 15508 reserve %.
VENDOR_BASE, VENDOR_LEN = 15500, 9
# 15507 numbers modes differently from the cloud's workMode.
VENDOR_MODE_TO_WORK_MODE = {1: 3, 2: 2, 3: 1}
# Firmware places the SunSpec map at different bases.
SUNSPEC_BASES = (40000, 0, 50000)
SUNSPEC_MARKER = [0x5375, 0x6E53]  # "SunS"


def _s16(value: int) -> int | None:
    if value == 0x8000:
        return None
    return value - 0x10000 if value >= 0x8000 else value


def _u16(value: int) -> int | None:
    return None if value == 0xFFFF else value


def _scaled(value: int | None, sf_reg: int) -> float | None:
    sf = _s16(sf_reg)
    if value is None or sf is None or not -10 <= sf <= 10:
        return None
    return value * 10.0**sf


@dataclass
class ModbusSnapshot:
    """Core readings available over Modbus; power in kW (+ import / + discharge)."""

    soc: float | None
    grid_kw: float | None
    battery_kw: float | None
    home_kw: float | None
    solar_kw: float | None
    work_mode: int | None
    reserve: int | None


class SunSpecClient:
    """Minimal read-only Modbus TCP client for the aGate."""

    def __init__(self, host: str, port: int = MODBUS_PORT, unit: int = 1, timeout: float = 5.0) -> None:
        """Initialize."""
        self.host = host
        self.port = port
        self.unit = unit
        self.timeout = timeout
        self.models: dict[int, int] = {}
        self._tid = 0
        self._lock = asyncio.Lock()

    async def _read(self, reader, writer, addr: int, count: int) -> list[int]:
        self._tid = (self._tid + 1) & 0xFFFF
        pdu = struct.pack(">BHH", 3, addr, count)
        writer.write(struct.pack(">HHHB", self._tid, 0, len(pdu) + 1, self.unit) + pdu)
        await writer.drain()
        tid, proto, length, _unit = struct.unpack(">HHHB", await reader.readexactly(7))
        if proto != 0 or not 2 <= length <= 254:
            raise ModbusError(f"read {addr}: bad header")
        body = await reader.readexactly(length - 1)
        if tid != self._tid:
            raise ModbusError(f"read {addr}: transaction mismatch")
        if body[0] == 0x83:
            raise ModbusError(f"read {addr}: exception {body[1] if len(body) > 1 else '?'}")
        if body[0] != 3 or len(body) != 2 + 2 * count:
            raise ModbusError(f"read {addr}: malformed reply")
        return list(struct.unpack(f">{count}H", body[2:]))

    async def read_many(self, ranges: list[tuple[int, int]]) -> list[list[int] | None]:
        """Read (address, count) ranges over one connection; failed ranges are None."""
        async with self._lock:
            try:
                return await asyncio.wait_for(self._read_ranges(ranges), self.timeout)
            except (OSError, TimeoutError, asyncio.IncompleteReadError) as err:
                raise ModbusError(f"{type(err).__name__} {err}") from err

    async def _read_ranges(self, ranges):
        reader, writer = await asyncio.open_connection(self.host, self.port)
        try:
            out: list[list[int] | None] = []
            for addr, count in ranges:
                try:
                    regs: list[int] = []
                    while count:
                        n = min(count, 120)
                        regs += await self._read(reader, writer, addr, n)
                        addr += n
                        count -= n
                    out.append(regs)
                except ModbusError:
                    out.append(None)
            return out
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def discover(self) -> None:
        """Find the SunSpec base and map model start addresses."""
        for base in SUNSPEC_BASES:
            (marker,) = await self.read_many([(base, 2)])
            if marker == SUNSPEC_MARKER:
                break
        else:
            raise ModbusError("no SunSpec map found")
        addr, models = base + 2, {}
        for _ in range(64):
            (hdr,) = await self.read_many([(addr, 2)])
            if hdr is None or hdr[0] == 0xFFFF:
                break
            models[hdr[0]] = addr
            addr += 2 + hdr[1]
        if not {701, 713, 714} <= set(models):
            raise ModbusError(f"SunSpec models missing (found {sorted(models)})")
        self.models = models

    async def snapshot(self) -> ModbusSnapshot:
        """Read the core readings."""
        if not self.models:
            await self.discover()
        m = self.models
        ranges = [(m[701], 117), (m[713], 9), (m[714], 18), (VENDOR_BASE, VENDOR_LEN)]
        if 502 in m:
            ranges.append((m[502], 24))
        a, b, c, v, *pv = await self.read_many(ranges)
        if a is None or b is None or c is None:
            raise ModbusError("core SunSpec models unreadable")

        def kw(regs, point, sf) -> float | None:
            watts = _scaled(_s16(regs[point]), regs[sf])
            return None if watts is None else watts / 1000

        solar = None
        if pv and pv[0] is not None:
            solar = kw(pv[0], M502["OutPw"], M502["W_SF"])
        if solar is None and v is not None and _u16(v[2]) is not None:
            solar = v[2] / 1000
        home = _u16(v[6]) if v is not None else None
        return ModbusSnapshot(
            soc=_scaled(_u16(b[M713["SoC"]]), b[M713["Pct_SF"]]),
            grid_kw=kw(a, M701["W"], M701["W_SF"]),
            battery_kw=kw(c, M714["DCW"], M714["DCW_SF"]),
            home_kw=None if home is None else home / 1000,
            solar_kw=None if solar is None else max(0.0, solar),
            work_mode=VENDOR_MODE_TO_WORK_MODE.get(v[7]) if v is not None else None,
            reserve=_u16(v[8]) if v is not None else None,
        )


def _kw(watts: Any) -> float:
    return float(watts or 0) / 1000


def grid_status_from_local(
    power_flow: dict[str, Any], grid: dict[str, Any] | None, offgrid: dict[str, Any] | None
) -> GridStatus:
    """Derive grid status; 1301's offgridreason means something else locally."""
    if offgrid and offgrid.get("offgridSet") == 1:
        return GridStatus.OFF
    if grid and grid.get("gridLineVol") is not None:
        volts = float(grid["gridLineVol"]) / 10
        return GridStatus.DOWN if volts < GRID_DOWN_VOLTS else GridStatus.NORMAL
    return GridStatus.DOWN if power_flow.get("elecnet_state") == 1 else GridStatus.NORMAL


def stats_from_local(
    power_flow: dict[str, Any],
    meter: dict[str, Any] | None,
    grid: dict[str, Any] | None,
    offgrid: dict[str, Any] | None,
    cloud_totals: Totals | None,
) -> Stats:
    """Build Stats from Direct Connect replies.

    1301 is the local twin of the cloud's 203, but in W rather than kW and with
    t_amb in tenths of a degree. It lacks the energy-flow breakdowns, which are
    taken from the last cloud reading.
    """
    pf = power_flow
    meter = meter or {}
    sns = [str(sn) for sn in pf.get("fhpSn") or []]
    mode = pf.get("mode")
    running_mode_id = None if mode in (None, STARTUP_MODE_ID) else int(mode)
    current = Current(
        _kw(pf.get("p_sun")),
        _kw(pf.get("p_gen")),
        int(pf.get("genStat") or 0) > 1,
        _kw(pf.get("p_fhp")),
        _kw(pf.get("p_uti")),
        _kw(pf.get("p_load")),
        float(pf.get("soc") or 0),
        float(meter.get("SW1ExpPower") or 0),
        float(meter.get("SW2ExpPower") or 0),
        float(meter.get("CarSWPower") or 0),
        grid_status_from_local(pf, grid, offgrid),
        pf.get("name"),
        {sn: float(p) for sn, p in zip(sns, pf.get("fhpPower") or [], strict=False)},
        running_mode_id,
        {sn: float(s) for sn, s in zip(sns, pf.get("fhpSoc") or [], strict=False)},
    )

    def breakdown(field: str) -> float | None:
        return getattr(cloud_totals, field) if cloud_totals else None

    totals = Totals(
        float(pf.get("kwh_fhp_chg") or 0),
        float(pf.get("kwh_fhp_di") or 0),
        float(pf.get("kwh_uti_in") or 0),
        float(pf.get("kwh_uti_out") or 0),
        float(pf.get("kwh_sun") or 0),
        float(pf.get("kwh_gen") or 0),
        float(pf.get("kwh_load") or 0),
        float(meter.get("SW1ExpEnergy") or 0),
        float(meter.get("SW2ExpEnergy") or 0),
        float(meter.get("CarSWExpEnergy") or 0),
        float(meter.get("CarSWImpEnergy") or 0),
        breakdown("solar_to_home"),
        breakdown("grid_to_home"),
        breakdown("battery_to_home"),
        breakdown("generator_to_home"),
        breakdown("grid_to_battery"),
        breakdown("solar_to_battery"),
        breakdown("solar_to_grid"),
        breakdown("battery_to_grid"),
        float(pf.get("t_amb") or 0) / 10,
    )
    return Stats(current, totals)


def select_local_profile(mode_list: dict[str, Any], work_mode: int) -> int | None:
    """Pick the profile id to activate; prefer the active one, then not "Default"."""
    candidates = [
        item
        for item in mode_list.get("list") or []
        if isinstance(item, dict) and item.get("scheduling_type") == work_mode
    ]
    if not candidates:
        return None
    for item in candidates:
        if item.get("id") == mode_list.get("current_id"):
            return int(item["id"])
    for item in candidates:
        if str(item.get("name", "")).strip().lower() != "default":
            return int(item["id"])
    return int(candidates[0]["id"])


def mode_status_from_local(mode_list: dict[str, Any], cloud: ModeStatus | None) -> ModeStatus:
    """Build ModeStatus from 1725; Storm Hedge and pending-change flags stay cloud-only."""
    current_id = mode_list.get("current_id")
    profiles: dict[int, str] = {}
    reserves: dict[str, int] = {}
    for item in mode_list.get("list") or []:
        key = WORK_MODE_MAP.get(item.get("scheduling_type"))
        if key is None or item.get("id") is None:
            continue
        profiles[int(item["id"])] = key
        if item.get("reserved_soc") is not None and (
            key not in reserves or item["id"] == current_id
        ):
            reserves[key] = int(item["reserved_soc"])
    mode_key = profiles.get(int(current_id)) if current_id is not None else None
    return ModeStatus(
        mode_key=mode_key,
        mode_name=MODE_LABELS.get(mode_key) if mode_key else None,
        current_mode_id=int(current_id) if current_id is not None else None,
        time_of_use_reserve=reserves.get("time_of_use"),
        self_consumption_reserve=reserves.get("self_consumption"),
        emergency_backup_reserve=reserves.get("emergency_backup"),
        storm_hedge_enabled=cloud.storm_hedge_enabled if cloud else None,
        tou_send_status=cloud.tou_send_status if cloud else None,
        stop_mode=cloud.stop_mode if cloud else None,
        profiles=profiles,
    )


def stats_from_modbus(snapshot: ModbusSnapshot, previous: Stats) -> Stats:
    """Overlay Modbus readings on the last Stats; Modbus has no daily energy."""
    fields = {
        "battery_soc": snapshot.soc,
        "grid_use": snapshot.grid_kw,
        "battery_use": snapshot.battery_kw,
        "home_load": snapshot.home_kw,
        "solar_production": snapshot.solar_kw,
    }
    current = dataclasses.replace(
        previous.current, **{k: v for k, v in fields.items() if v is not None}
    )
    return Stats(current, previous.totals)
