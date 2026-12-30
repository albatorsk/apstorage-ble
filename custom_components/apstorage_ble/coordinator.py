"""Polling coordinator for the APstorage BLE integration.

Every poll opens one BLE connection, reads live data (`getDeviceLastDataLocal`),
the operating-mode settings (`energyStrategy` on newer firmware, `getsysmode` on
older; both are asked) and disconnects. `deviceInfo`
(device ID, firmware, Wi-Fi) is read on the first poll and then every few hours.
Writes use their own short connection and update the data from the read-back.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
import logging
import time
from typing import Any, TypeVar

from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN
from .models import MODE_TO_STRATEGY, STRATEGY_TO_MODE, PCSData
from .pcs_client import PCSClient, PCSDeviceError, PCSError
from .protocol import normalize_mode_code, supports_backup_soc
from .schedule import build_strategy_plans

_LOGGER = logging.getLogger(__name__)

_T = TypeVar("_T")

DEVICE_INFO_REFRESH_SECONDS = 6 * 3600
# How often to ask the PCS to check the APsystems cloud for newer firmware
# (set/checkPcsVersion), and how long to wait before reading the result.
FIRMWARE_CHECK_INTERVAL_SECONDS = 24 * 3600
FIRMWARE_CHECK_RESULT_DELAY_SECONDS = 60
# Keep showing the last values through this many failed polls in a row.
MAX_TOLERATED_POLL_FAILURES = 3
# Peak shaving (energyStrategy): limit range the app accepts, and the defaults it
# uses when the PCS has none (all day; the old peakPower default).
PEAK_SHAVING_MIN_W = 0  # the PCS accepts 0 (tested on an ELT-12)
PEAK_SHAVING_MAX_W = 50000
PEAK_SHAVING_DEFAULT_W = 5000
PEAK_SHAVING_ALL_DAY = ["00002400"]
# Treat energyStrategy as unsupported after this many reads in a row without an answer.
ENERGY_STRATEGY_MAX_MISSES = 3
# Power for schedule windows on newer firmware, where each window has its own. The app has
# no default; 5000 W is what an ELT-12 had in its own plan.
SCHEDULE_DEFAULT_POWER_W = 5000
# The PCS restarts after set/pcsReboot and may not answer the request.
REBOOT_REFRESH_DELAY_SECONDS = 60

# Defaults the app uses for missing setsysmode fields.
_SYSMODE_DEFAULTS = {
    "valleycharge": "1",
    "backupSOC": "50",
    "peakPower": "5000",
    "sellingFirst": "0",
}


ALL_WEEKDAYS = [1, 2, 3, 4, 5, 6, 7]


def _int(value: Any) -> int | None:
    """An integer setting; the PCS sends numbers as strings."""
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class APstorageCoordinator(DataUpdateCoordinator[PCSData]):
    """Polls one APstorage PCS over BLE and runs its write commands."""

    def __init__(
        self,
        hass: HomeAssistant,
        logger: logging.Logger,
        *,
        address: str,
        name: str,
        ble_name: str | None,
        poll_interval_seconds: int,
    ) -> None:
        super().__init__(
            hass,
            logger,
            name=f"{DOMAIN} {name}",
            update_interval=timedelta(seconds=poll_interval_seconds),
        )
        self._address = address
        self._device_name = name
        self._client = PCSClient(ble_name)
        self._lock = asyncio.Lock()
        self._shutdown = False
        self._device_info_read_at: float | None = None
        self._firmware_check_sent_at: float | None = None
        self._firmware_reread_at: float | None = None  # read pcsVersion again after a check
        self._reboot_refresh: asyncio.TimerHandle | None = None
        # True for good once the PCS has answered energyStrategy. None until known, False
        # after several misses: older firmware doesn't answer it, so it is then only asked
        # again when deviceInfo is refreshed.
        self._energy_strategy_supported: bool | None = None
        self._energy_strategy_misses = 0

        self.total_poll_attempts = 0
        self.successful_poll_count = 0
        self.consecutive_poll_failures = 0
        self.last_successful_poll_at: datetime | None = None
        self.last_poll_error: str | None = None

        self._last_system_mode_write: dict[str, Any] | None = None
        self._last_backup_soc_write: dict[str, Any] | None = None
        self._last_system_mode_payload_read: dict[str, Any] | None = None
        self._last_version_probe_read: dict[str, Any] | None = None
        self._last_advanced_schedule_write: dict[str, Any] | None = None
        self._last_peak_valley_schedule_write: dict[str, Any] | None = None
        self._last_buzzer_mode_write: dict[str, Any] | None = None
        self._last_clear_buzzer_write: dict[str, Any] | None = None
        self._last_pcs_reboot_write: dict[str, Any] | None = None
        self._last_selling_first_write: dict[str, Any] | None = None
        self._last_valley_charge_write: dict[str, Any] | None = None
        self._last_peak_power_write: dict[str, Any] | None = None
        self._last_peak_shaving_write: dict[str, Any] | None = None

    # ------------------------------------------------------------ state

    @property
    def runtime_available(self) -> bool:
        """True while recent data from the PCS is available."""
        return self.last_update_success and self.data is not None

    @property
    def energy_strategy_supported(self) -> bool | None:
        """Whether the PCS answers energyStrategy (newer firmware); None until known."""
        return self._energy_strategy_supported

    @property
    def connection_quality(self) -> float | None:
        """Share of successful polls, in percent."""
        if not self.total_poll_attempts:
            return None
        return round(100.0 * self.successful_poll_count / self.total_poll_attempts, 1)

    @property
    def ble_att_mtu(self) -> int | None:
        """ATT MTU negotiated on the last connection."""
        return self._client.last_mtu

    def _ble_device(self) -> Any:
        ble_device = bluetooth.async_ble_device_from_address(
            self.hass, self._address, connectable=True
        )
        if ble_device is None:
            raise PCSError(
                f"{self._address} is not in range of a connectable Bluetooth adapter or proxy"
            )
        return ble_device

    async def async_shutdown(self) -> None:
        """Stop polling and cancel pending work."""
        self._shutdown = True
        if self._reboot_refresh is not None:
            self._reboot_refresh.cancel()
            self._reboot_refresh = None
        await super().async_shutdown()

    # ------------------------------------------------------------ polling

    async def _async_update_data(self) -> PCSData:
        """Read live data, getsysmode and (now and then) deviceInfo."""
        if self._shutdown:
            raise UpdateFailed("shutting down")
        self.total_poll_attempts += 1
        now = time.monotonic()
        want_info = (
            self._device_info_read_at is None
            or now - self._device_info_read_at > DEVICE_INFO_REFRESH_SECONDS
        )
        want_firmware = want_info or (
            self._firmware_reread_at is not None and now >= self._firmware_reread_at
        )
        want_check = (
            self._firmware_check_sent_at is None
            or now - self._firmware_check_sent_at > FIRMWARE_CHECK_INTERVAL_SECONDS
        )
        want_strategy = self._energy_strategy_supported is not False or want_info
        try:
            async with self._lock:
                result = await self._client.async_read(
                    self._ble_device(),
                    device_info=want_info,
                    sysmode=True,
                    energy_strategy=want_strategy,
                    firmware=want_firmware,
                    request_update_check=want_check,
                )
        except PCSError as err:
            self.consecutive_poll_failures += 1
            self.last_poll_error = str(err)
            if self.data is not None and self.consecutive_poll_failures < MAX_TOLERATED_POLL_FAILURES:
                self.logger.debug(
                    "Poll %d failed (%s); keeping last values", self.consecutive_poll_failures, err
                )
                return self.data
            raise UpdateFailed(str(err)) from err

        data = self.data or PCSData()
        data.apply_last_data(result.last_data)
        if result.sysmode is not None:
            data.apply_sysmode(result.sysmode)
        if want_strategy:
            self._note_energy_strategy(result.energy_strategy)
            if result.energy_strategy is not None:
                data.apply_energy_strategy(result.energy_strategy)
        if result.device_info is not None:
            data.apply_device_info(result.device_info)
            self._device_info_read_at = time.monotonic()
        if result.config_info is not None:
            data.apply_config_info(result.config_info)
        if result.firmware is not None:
            data.apply_pcs_version(result.firmware)
        if want_firmware:
            self._firmware_reread_at = None
        if want_check:
            # Try again tomorrow even if the PCS refused; it may have no Wi-Fi.
            self._firmware_check_sent_at = now
            if result.update_check_sent:
                self._firmware_reread_at = now + FIRMWARE_CHECK_RESULT_DELAY_SECONDS
        if not data.device_id:
            data.device_id = result.device_id

        self.successful_poll_count += 1
        self.consecutive_poll_failures = 0
        self.last_poll_error = None
        self.last_successful_poll_at = datetime.now(timezone.utc)
        return data

    # ------------------------------------------------------------ writes

    async def _async_run(
        self,
        record_attr: str,
        requested: dict[str, Any],
        operation: Callable[[Any], Awaitable[_T]],
    ) -> _T:
        """Run one BLE operation, record its outcome and raise HomeAssistantError on failure."""
        record: dict[str, Any] = {"ok": False, "code": None, "message": None, **requested}
        try:
            async with self._lock:
                result = await operation(self._ble_device())
        except PCSDeviceError as err:
            record.update(code=err.code, message=err.message or str(err))
            raise HomeAssistantError(f"APstorage PCS rejected the change: {err}") from err
        except PCSError as err:
            record.update(code="error", message=str(err))
            raise HomeAssistantError(f"APstorage PCS did not respond: {err}") from err
        else:
            record.update(ok=True, code=200, message="ok")
            return result
        finally:
            record["at"] = _now_iso()
            setattr(self, record_attr, record)
            self.async_update_listeners()

    def _note_energy_strategy(self, strategy: dict[str, Any] | None) -> None:
        """Track whether the PCS answers energyStrategy; one missed reply proves nothing."""
        if strategy is not None:
            self._energy_strategy_supported = True
            self._energy_strategy_misses = 0
        elif self._energy_strategy_supported is not True:
            self._energy_strategy_misses += 1
            if self._energy_strategy_misses >= ENERGY_STRATEGY_MAX_MISSES:
                self._energy_strategy_supported = False

    async def _async_uses_energy_strategy(self) -> bool:
        """Whether modes are set through energyStrategy; asks the PCS if not known yet.

        Newer firmware accepts setsysmode with code 200 but ignores it, so guessing wrong
        would look like a change that worked.
        """
        if self._energy_strategy_supported is None:
            try:
                async with self._lock:
                    strategy = await self._client.async_probe_energy_strategy(self._ble_device())
            except PCSError as err:
                raise HomeAssistantError(f"APstorage PCS did not respond: {err}") from err
            self._note_energy_strategy(strategy)
        return self._energy_strategy_supported is True

    async def _async_require_sysmode(self, setting: str) -> None:
        """Refuse a setting that newer firmware no longer takes from getsysmode."""
        if await self._async_uses_energy_strategy():
            raise HomeAssistantError(
                f"{setting} is only used by older PCS firmware; this PCS ignores it"
            )

    async def _async_update_strategy(
        self,
        record_attr: str,
        requested: dict[str, Any],
        build: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> None:
        """Change energyStrategy settings and apply the read-back to the data."""
        strategy = await self._async_run(
            record_attr,
            requested,
            lambda ble_device: self._client.async_update_energy_strategy(ble_device, build),
        )
        if self.data is not None:
            self.data.apply_energy_strategy(strategy)
            self.async_update_listeners()

    async def _async_update_sysmode(
        self,
        record_attr: str,
        requested: dict[str, Any],
        mutate: Callable[[dict[str, Any]], None],
    ) -> None:
        """Change getsysmode settings and apply the read-back to the data."""
        sysmode = await self._async_run(
            record_attr,
            requested,
            lambda ble_device: self._client.async_update_sysmode(ble_device, mutate),
        )
        if self.data is not None:
            self.data.apply_sysmode(sysmode)
            self.async_update_listeners()

    async def async_set_system_mode(self, mode: int) -> None:
        """Set the operating mode (0..6)."""
        if mode < 0 or mode > 6:
            raise HomeAssistantError(f"Invalid system mode {mode}; use 0..6")

        if await self._async_uses_energy_strategy():
            strategy_mode = MODE_TO_STRATEGY.get(str(mode))
            if strategy_mode is None:
                raise HomeAssistantError(f"System mode {mode} doesn't exist on this PCS firmware")

            def build(current: dict[str, Any]) -> dict[str, Any]:
                settings: dict[str, Any] = {"mode": strategy_mode}
                if strategy_mode == "1":
                    settings["AMI"] = current.get("AMI") or {"status": "0"}
                elif strategy_mode == "3":
                    # The app always sends the plans along with this mode.
                    if not current.get("TMI"):
                        raise PCSDeviceError(
                            "set/energyStrategy",
                            "no_schedule",
                            "the PCS has no schedule; set one with apstorage_ble.set_advanced_schedule",
                        )
                    settings["TMI"] = current["TMI"]
                return settings

            await self._async_update_strategy(
                "_last_system_mode_write", {"requested_mode": str(mode)}, build
            )
            return

        def mutate(payload: dict[str, Any]) -> None:
            payload["mode"] = str(mode)
            for key, value in _SYSMODE_DEFAULTS.items():
                payload.setdefault(key, value)

        await self._async_update_sysmode(
            "_last_system_mode_write", {"requested_mode": str(mode)}, mutate
        )

    async def async_set_backup_soc(self, backup_soc: int) -> None:
        """Set the backup SoC (10..90 %), in the modes where supports_backup_soc allows it."""
        if backup_soc < 10 or backup_soc > 90:
            raise HomeAssistantError(f"Invalid backup SOC {backup_soc}; use 10..90")

        if await self._async_uses_energy_strategy():

            def build(current: dict[str, Any]) -> dict[str, Any]:
                mode = STRATEGY_TO_MODE.get(str(current.get("mode")))
                if not supports_backup_soc(mode, energy_strategy=True):
                    raise PCSDeviceError(
                        "set/energyStrategy", "not_applicable", "backup SOC can't be changed in this mode"
                    )
                minimum = _int(current.get("BM"))
                if minimum is not None and backup_soc < minimum:
                    raise PCSDeviceError(
                        "set/energyStrategy", "out_of_range", f"the PCS allows {minimum} % or more"
                    )
                settings = {"BUS": str(int(backup_soc))}
                # The discharge stop SoC may not be above the backup SoC.
                stop = _int(current.get("DLS"))
                if stop is not None and stop > backup_soc:
                    settings["DLS"] = settings["BUS"]
                return settings

            await self._async_update_strategy(
                "_last_backup_soc_write", {"requested_backup_soc": int(backup_soc)}, build
            )
            return

        def mutate(payload: dict[str, Any]) -> None:
            if normalize_mode_code(payload.get("mode")) not in {"1", "3"}:
                raise PCSDeviceError(
                    "setsysmode", "not_applicable", "backup SOC can only be changed in mode 1 or 3"
                )
            payload["backupSOC"] = str(int(backup_soc))
            for key, value in _SYSMODE_DEFAULTS.items():
                payload.setdefault(key, value)

        await self._async_update_sysmode(
            "_last_backup_soc_write", {"requested_backup_soc": int(backup_soc)}, mutate
        )

    async def async_set_selling_first(self, enabled: bool) -> None:
        """Turn selling-first on or off."""
        await self._async_require_sysmode("Selling First")

        def mutate(payload: dict[str, Any]) -> None:
            payload["sellingFirst"] = "1" if enabled else "0"

        await self._async_update_sysmode(
            "_last_selling_first_write", {"requested_selling_first": bool(enabled)}, mutate
        )

    async def async_set_valley_charge(self, enabled: bool) -> None:
        """Turn grid charging during valley hours on or off."""
        await self._async_require_sysmode("Valley Charge")

        def mutate(payload: dict[str, Any]) -> None:
            payload["valleycharge"] = "1" if enabled else "0"

        await self._async_update_sysmode(
            "_last_valley_charge_write", {"requested_valley_charge": bool(enabled)}, mutate
        )

    async def async_set_peak_power(self, peak_power: int) -> None:
        """Set the peak-shaving limit (100..50000 W); only in mode 5."""
        if peak_power < 100 or peak_power > 50000:
            raise HomeAssistantError(f"Invalid peak power {peak_power}; use 100..50000 W")
        await self._async_require_sysmode("Peak Power")

        def mutate(payload: dict[str, Any]) -> None:
            if normalize_mode_code(payload.get("mode")) != "5":
                raise PCSDeviceError(
                    "setsysmode",
                    "not_applicable",
                    "peak power can only be changed in mode 5 (Peak Shaving)",
                )
            payload["peakPower"] = str(int(peak_power))

        await self._async_update_sysmode(
            "_last_peak_power_write", {"requested_peak_power": int(peak_power)}, mutate
        )

    async def _async_set_energy_strategy(
        self, requested: dict[str, Any], settings: dict[str, Any]
    ) -> None:
        strategy = await self._async_run(
            "_last_peak_shaving_write",
            requested,
            lambda ble_device: self._client.async_set_energy_strategy(ble_device, settings),
        )
        if self.data is not None:
            self.data.apply_energy_strategy(strategy)
            self.async_update_listeners()

    def _peak_shaving_settings(self, limit: int) -> dict[str, Any]:
        """{"PS": "1", "PSI": {...}} with the limit and the current time windows."""
        times = (self.data.peak_shaving_times if self.data else None) or PEAK_SHAVING_ALL_DAY
        return {"PS": "1", "PSI": {"P": str(int(limit)), "PST": list(times)}}

    async def async_set_peak_shaving(self, enabled: bool) -> None:
        """Turn peak shaving (energyStrategy PS) on or off; it works with any mode."""
        if enabled:
            limit = self.data.peak_shaving_limit if self.data else None
            if limit is None:  # 0 is a valid limit, so test for None
                limit = PEAK_SHAVING_DEFAULT_W
            settings = self._peak_shaving_settings(limit)
        else:
            settings = {"PS": "0"}  # what the app sends to turn it off
        await self._async_set_energy_strategy({"requested_peak_shaving": bool(enabled)}, settings)

    async def async_set_peak_shaving_limit(self, limit: int) -> None:
        """Set the peak shaving limit, the maximum grid import in W."""
        if limit < PEAK_SHAVING_MIN_W or limit > PEAK_SHAVING_MAX_W:
            raise HomeAssistantError(
                f"Invalid peak shaving limit {limit}; use {PEAK_SHAVING_MIN_W}..{PEAK_SHAVING_MAX_W} W"
            )
        if not (self.data and self.data.peak_shaving):
            # The app only sends the limit together with PS "1".
            raise HomeAssistantError("Turn Peak Shaving on before changing its limit")
        await self._async_set_energy_strategy(
            {"requested_peak_shaving_limit": int(limit)}, self._peak_shaving_settings(limit)
        )

    async def async_set_peak_valley_schedule(
        self, *, peak_time: list[str], valley_time: list[str]
    ) -> None:
        """Switch to mode 0 with the given peak (discharge) and valley (charge) windows.

        Newer firmware has no mode 0; the app uses Time-Based Control instead.
        """
        if await self._async_uses_energy_strategy():
            await self._async_set_strategy_schedule(
                "_last_peak_valley_schedule_write",
                {"requested_peak_time": list(peak_time), "requested_valley_time": list(valley_time)},
                [{"W": ALL_WEEKDAYS, "peakTime": peak_time, "valleyTime": valley_time}],
            )
            return

        def mutate(payload: dict[str, Any]) -> None:
            payload["mode"] = "0"
            payload["peakTime"] = list(peak_time) if peak_time else None
            payload["valleyTime"] = list(valley_time) if valley_time else None
            payload["schedule"] = None
            for key, value in _SYSMODE_DEFAULTS.items():
                payload.setdefault(key, value)

        await self._async_update_sysmode(
            "_last_peak_valley_schedule_write",
            {"requested_peak_time": list(peak_time), "requested_valley_time": list(valley_time)},
            mutate,
        )

    async def _async_set_strategy_schedule(
        self,
        record_attr: str,
        requested: dict[str, Any],
        plans: list[dict[str, Any]],
        *,
        charge_power: int | None = None,
        discharge_power: int | None = None,
        charge_from_grid: bool | None = None,
        discharge_to_grid: bool | None = None,
    ) -> None:
        """Switch to Time-Based Control with the given weekly plans through energyStrategy."""
        tmi = build_strategy_plans(
            plans,
            charge_power=SCHEDULE_DEFAULT_POWER_W if charge_power is None else charge_power,
            discharge_power=SCHEDULE_DEFAULT_POWER_W if discharge_power is None else discharge_power,
            charge_from_grid=charge_from_grid is not False,
            discharge_to_grid=bool(discharge_to_grid),
        )
        await self._async_update_strategy(record_attr, requested, lambda _: {"mode": "3", "TMI": tmi})

    async def async_set_advanced_schedule(
        self,
        *,
        peak_time: list[str],
        valley_time: list[str],
        schedule: list[Any] | None = None,
        **window_settings: Any,
    ) -> None:
        """Switch to mode 3 with daily peak/valley windows or weekly plans.

        `window_settings` (charge_power, discharge_power, charge_from_grid,
        discharge_to_grid) apply to every window and need energyStrategy.
        """
        schedule_items = list(schedule or [])
        window_settings = {key: value for key, value in window_settings.items() if value is not None}

        if await self._async_uses_energy_strategy():
            await self._async_set_strategy_schedule(
                "_last_advanced_schedule_write",
                {
                    "requested_peak_time": list(peak_time),
                    "requested_valley_time": list(valley_time),
                    "requested_schedule": schedule_items,
                    **{f"requested_{key}": value for key, value in window_settings.items()},
                },
                schedule_items
                or [{"W": ALL_WEEKDAYS, "peakTime": peak_time, "valleyTime": valley_time}],
                **window_settings,
            )
            return
        if window_settings:
            raise HomeAssistantError(
                f"{', '.join(sorted(window_settings))} needs newer PCS firmware than this PCS has"
            )

        def mutate(payload: dict[str, Any]) -> None:
            payload["mode"] = "3"
            if schedule_items:
                # Weekly plans [{W, peakTime, valleyTime}]; the app sends the
                # flat lists as [] alongside them.
                payload["peakTime"] = []
                payload["valleyTime"] = []
                payload["schedule"] = schedule_items
            else:
                payload["peakTime"] = list(peak_time)
                payload["valleyTime"] = list(valley_time)
                payload["schedule"] = None
            for key, value in _SYSMODE_DEFAULTS.items():
                payload.setdefault(key, value)

        await self._async_update_sysmode(
            "_last_advanced_schedule_write",
            {
                "requested_peak_time": list(peak_time),
                "requested_valley_time": list(valley_time),
                "requested_schedule": schedule_items,
            },
            mutate,
        )

    async def async_set_buzzer_mode(self, mode: int) -> None:
        """Set the buzzer mode (0 = Silent, 1 = Normal)."""
        if mode not in (0, 1):
            raise HomeAssistantError(f"Invalid buzzer mode {mode}; use 0 or 1")
        # The app sends `status`; `mode` is kept for firmware that used it.
        await self._async_run(
            "_last_buzzer_mode_write",
            {"requested_buzzer_mode": str(mode)},
            lambda ble_device: self._client.async_command(
                ble_device, "set/buzzerMode", {"status": str(mode), "mode": str(mode)}
            ),
        )
        if self.data is not None:
            self.data.buzzer = mode
            self.async_update_listeners()

    async def async_clear_buzzer(self) -> None:
        """Silence an active buzzer alarm."""
        await self._async_run(
            "_last_clear_buzzer_write",
            {},
            lambda ble_device: self._client.async_command(ble_device, "setClearBuzzer"),
        )

    async def async_reboot_pcs(self) -> None:
        """Restart the PCS; it may drop the connection before answering."""

        async def reboot(ble_device: Any) -> None:
            try:
                await self._client.async_command(ble_device, "set/pcsReboot")
            except PCSDeviceError:
                raise
            except PCSError as err:
                _LOGGER.debug("No reply to set/pcsReboot (PCS restarting?): %s", err)

        await self._async_run("_last_pcs_reboot_write", {}, reboot)
        if self._reboot_refresh is not None:
            self._reboot_refresh.cancel()
        self._reboot_refresh = self.hass.loop.call_later(
            REBOOT_REFRESH_DELAY_SECONDS,
            lambda: self.hass.async_create_task(self.async_request_refresh()),
        )

    # ------------------------------------------------------------ diagnostic reads

    async def async_read_system_mode_payload(self) -> dict[str, Any]:
        """Read getsysmode and return it as {ok, code, message, storage_id, payload}."""
        result: dict[str, Any] = {
            "ok": False,
            "code": None,
            "message": None,
            "storage_id": self._client.device_id,
            "payload": None,
        }
        try:
            async with self._lock:
                payload = await self._client.async_get(self._ble_device(), "getsysmode")
        except PCSDeviceError as err:
            result.update(code=err.code, message=err.message or str(err))
        except PCSError as err:
            result.update(code="error", message=str(err))
        else:
            result.update(ok=True, code=200, message="ok", payload=payload)
            if self.data is not None:
                self.data.apply_sysmode(payload)
        result["at"] = _now_iso()
        self._last_system_mode_payload_read = result
        self.async_update_listeners()
        return result

    async def async_probe_version_once(self) -> dict[str, Any]:
        """Read deviceInfo now and return the firmware versions."""
        result: dict[str, Any] = {"ok": False, "message": None, "versions": {}}
        try:
            async with self._lock:
                info = await self._client.async_get(self._ble_device(), "deviceInfo")
        except PCSError as err:
            result["message"] = str(err)
        else:
            versions = {
                key: str(info[key])
                for key in ("dcmVer", "moduleVer1", "moduleVer2", "moduleVer3")
                if info.get(key)
            }
            result.update(ok=True, message="ok", versions=versions)
            if self.data is not None:
                self.data.apply_device_info(info)
            self._device_info_read_at = time.monotonic()
        result["at"] = _now_iso()
        self._last_version_probe_read = result
        self.async_update_listeners()
        return result

    # ------------------------------------------------------------ last results

    @property
    def last_system_mode_write(self) -> dict[str, Any] | None:
        return self._last_system_mode_write

    @property
    def last_backup_soc_write(self) -> dict[str, Any] | None:
        return self._last_backup_soc_write

    @property
    def last_system_mode_payload_read(self) -> dict[str, Any] | None:
        return self._last_system_mode_payload_read

    @property
    def last_version_probe_read(self) -> dict[str, Any] | None:
        return self._last_version_probe_read

    @property
    def last_advanced_schedule_write(self) -> dict[str, Any] | None:
        return self._last_advanced_schedule_write

    @property
    def last_peak_valley_schedule_write(self) -> dict[str, Any] | None:
        return self._last_peak_valley_schedule_write

    @property
    def last_buzzer_mode_write(self) -> dict[str, Any] | None:
        return self._last_buzzer_mode_write

    @property
    def last_clear_buzzer_write(self) -> dict[str, Any] | None:
        return self._last_clear_buzzer_write

    @property
    def last_pcs_reboot_write(self) -> dict[str, Any] | None:
        return self._last_pcs_reboot_write

    @property
    def last_selling_first_write(self) -> dict[str, Any] | None:
        return self._last_selling_first_write

    @property
    def last_valley_charge_write(self) -> dict[str, Any] | None:
        return self._last_valley_charge_write

    @property
    def last_peak_power_write(self) -> dict[str, Any] | None:
        return self._last_peak_power_write

    @property
    def last_peak_shaving_write(self) -> dict[str, Any] | None:
        return self._last_peak_shaving_write
