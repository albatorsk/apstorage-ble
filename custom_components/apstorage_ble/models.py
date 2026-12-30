"""Data models for the APstorage PCS."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


# Off-grid readings in a row needed before Grid Status shows Off-grid.
OFF_GRID_CONFIRM_POLLS = 2

# Newer firmware runs the mode in energyStrategy, which numbers the modes differently;
# getsysmode is still answered there but no longer controls the PCS. The integration
# uses the getsysmode codes everywhere and translates here (as the EMA app does).
STRATEGY_TO_MODE = {"1": "6", "2": "1", "3": "3", "4": "4"}
MODE_TO_STRATEGY = {mode: strategy for strategy, mode in STRATEGY_TO_MODE.items()}


@dataclass
class PCSData:
    """Values read from the APstorage PCS.

    Units: W, kWh, %, kg. None means the PCS did not report the value.
    """

    # --- Battery (getDeviceLastDataLocal) ---
    battery_soc: float | None = None             # % (SSOC)
    battery_power: float | None = None           # W discharging (P0)
    battery_charging_power: float | None = None  # W charging (P1)
    battery_capacity: float | None = None        # kWh, see _set_capacity
    battery_charged_energy: float | None = None      # kWh today (DE1)
    battery_discharged_energy: float | None = None   # kWh today (DE0)
    battery_flow_state: str | None = None        # Charging / Discharging / Holding
    min_soc: float | None = None                 # % (ABD.SM or getsysmode socMin)

    # --- PV / load / grid ---
    pv_power: float | None = None                # W (P2)
    pv_energy_produced: float | None = None      # kWh today (DE2)
    load_power: float | None = None              # W (P3)
    total_consumed_daily: float | None = None    # kWh today (DE3)
    grid_export_power: float | None = None       # W (P4)
    grid_import_power: float | None = None       # W (P5)
    grid_power: float | None = None              # W, > 0 import, < 0 export
    grid_exported_energy: float | None = None    # kWh today (DE4)
    grid_imported_energy: float | None = None    # kWh today (DE5)
    grid_status: str | None = None               # On-grid / Off-grid (ABD.GS, debounced)
    generator_power: float | None = None         # W (P6)
    generator_status: str | None = None          # raw ABD.GES

    # --- Lifetime ---
    total_produced: float | None = None          # kWh (T2)
    total_consumed: float | None = None          # kWh (T3)
    co2_reduction: float | None = None           # kg (CO2)

    # --- Operating mode (energyStrategy, or getsysmode on older firmware) ---
    system_mode: str | None = None               # mode code "0".."6", getsysmode numbering
    live_mode: str | None = None                 # raw MODE from live data; energyStrategy numbering on newer firmware
    system_state: str | None = None              # legacy mode label; unused by this firmware
    storage_status: str | None = None            # raw status/STA from live data
    backup_soc: float | None = None              # %
    selling_first: bool | None = None
    valley_charge: bool | None = None
    peak_power: int | None = None                # W, peak-shaving limit (mode 5)
    price_area: str | None = None                # e.g. SE4
    sysmode: dict[str, Any] | None = None        # raw getsysmode data

    # --- Energy strategy (energyStrategy; newer firmware, None if not answered) ---
    peak_shaving: bool | None = None             # PS: limit grid import, works with any mode
    peak_shaving_limit: int | None = None        # W, PSI.P: maximum grid import
    peak_shaving_times: list[str] | None = None  # PSI.PST: "HHMMHHMM" windows
    energy_strategy: dict[str, Any] | None = None  # raw energyStrategy data

    # --- Buzzer ---
    buzzer: int | None = None                    # 0 = Silent, 1 = Normal (BUZ)
    buzzer_alarm: bool | None = None             # any of BUZAlarm1..3 set

    # --- Device (deviceInfo) ---
    device_id: str | None = None
    device_type: str | None = None               # devType
    pcs_firmware_version: str | None = None      # moduleVer1_moduleVer2_moduleVer3
    comm_firmware_version: str | None = None     # dcmVer
    firmware_installed: str | None = None        # pcsVersion CV / current_version
    firmware_latest: str | None = None           # pcsVersion LV / latest_version (as last checked by the PCS)
    wifi_ssid: str | None = None
    wifi_rssi: float | None = None               # dBm
    wifi_ip: str | None = None
    cloud_connected: bool | None = None          # connetStatus (sic)
    device_time: str | None = None               # deviceTime from the live-data reply

    # Capacity as reported by each source; 0 means "not set" and is ignored.
    _capacity_by_source: dict[str, float] = field(default_factory=dict, init=False, repr=False)
    # Polls in a row in which the PCS reported off-grid (GS other than "0").
    _off_grid_polls: int = field(default=0, init=False, repr=False)
    _cached_fw_version_source: str | None = field(default=None, init=False, repr=False)
    _cached_fw_version_parts: tuple[str | None, str | None, str | None] = field(
        default=(None, None, None), init=False, repr=False
    )

    @staticmethod
    def _split_version_parts(value: str | None) -> tuple[str | None, str | None, str | None]:
        """Split underscore-delimited version strings into up to three parts."""
        if value is None:
            return (None, None, None)
        parts: list[str | None] = [part.strip() for part in str(value).split("_") if part.strip()]
        while len(parts) < 3:
            parts.append(None)
        return (parts[0], parts[1], parts[2])

    def _firmware_parts(self) -> tuple[str | None, str | None, str | None]:
        """Return cached split parts for pcs_firmware_version."""
        if self.pcs_firmware_version != self._cached_fw_version_source:
            self._cached_fw_version_source = self.pcs_firmware_version
            self._cached_fw_version_parts = self._split_version_parts(self.pcs_firmware_version)
        return self._cached_fw_version_parts

    @property
    def pcs_firmware_version_1(self) -> str | None:
        return self._firmware_parts()[0]

    @property
    def pcs_firmware_version_2(self) -> str | None:
        return self._firmware_parts()[1]

    @property
    def pcs_firmware_version_3(self) -> str | None:
        return self._firmware_parts()[2]

    @property
    def signed_battery_power(self) -> float | None:
        """Return net signed battery power in watts.

        Positive values mean the battery is discharging.
        Negative values mean the battery is charging.
        """
        if self.battery_power is None and self.battery_charging_power is None:
            return None

        discharging = float(self.battery_power or 0.0)
        charging = float(self.battery_charging_power or 0.0)

        if discharging < 0:
            return discharging

        return discharging - charging

    # ------------------------------------------------------------ parsing

    def apply_last_data(self, data: dict[str, Any], device_time: Any = None) -> None:
        """Update from a getDeviceLastDataLocal `data` dict (compact or legacy keys, §9)."""
        def pick(*keys: str) -> Any:
            for key in keys:
                value = data.get(key)
                if value not in (None, "", "null"):
                    return value
            return None

        self.battery_soc = _num(pick("SSOC", "SOC"))
        self.battery_power = _num(pick("P0", "dischargePower", "dischargePwoer"))
        self.battery_charging_power = _num(pick("P1", "chargePower"))
        self.pv_power = _num(pick("P2", "PVPower"))
        self.load_power = _num(pick("P3", "OperatingLoad"))
        self.grid_export_power = _num(pick("P4", "ToGridPower"))
        self.grid_import_power = _num(pick("P5", "FromGridPower"))
        self.generator_power = _num(pick("P6"))
        if self.grid_import_power is not None or self.grid_export_power is not None:
            self.grid_power = (self.grid_import_power or 0.0) - (self.grid_export_power or 0.0)
        else:
            self.grid_power = None

        self._set_capacity("live", pick("Capacity"))

        # Today's energy, DE0..DE5; older firmware lists it in SD[FL].DE.
        daily = {f"DE{i}": _num(pick(f"DE{i}")) for i in range(6)}
        for item in data.get("SD") or []:
            if isinstance(item, dict) and str(item.get("FL", "")).isdigit():
                daily.setdefault(f"DE{item['FL']}", None)
                if daily[f"DE{item['FL']}"] is None:
                    daily[f"DE{item['FL']}"] = _num(item.get("DE"))
        self.battery_discharged_energy = daily.get("DE0")
        self.battery_charged_energy = daily.get("DE1")
        self.pv_energy_produced = daily.get("DE2")
        self.total_consumed_daily = daily.get("DE3")
        self.grid_exported_energy = daily.get("DE4")
        self.grid_imported_energy = daily.get("DE5")

        self.total_produced = _num(pick("T2"))
        self.total_consumed = _num(pick("T3"))
        self.co2_reduction = _num(pick("CO2"))

        mode = pick("MODE", "MOD")
        self.live_mode = None if mode is None else str(mode)
        # The configured mode comes from energyStrategy or getsysmode; a failed read keeps
        # the mode. The live MODE only stands in before the first read, and not for "1" and
        # "2", which mean different modes on older and newer firmware.
        if self.sysmode is None and self.energy_strategy is None and self.live_mode not in (None, "1", "2"):
            self.system_mode = self.live_mode
        status = pick("status", "STA")
        self.storage_status = None if status is None else str(status)

        buzzer = _num(pick("BUZ"))
        self.buzzer = None if buzzer is None else int(buzzer)
        alarms = [pick(f"BUZAlarm{i}") for i in (1, 2, 3)]
        if any(value is not None for value in alarms):
            self.buzzer_alarm = any(str(value) not in ("0", "None") for value in alarms if value is not None)

        pcs = data.get("ABD")
        if isinstance(pcs, list):
            pcs = next((item for item in pcs if isinstance(item, dict)), None)
        if isinstance(pcs, dict):
            grid = pcs.get("GS")
            if grid not in (None, ""):
                self._apply_grid_flag(str(grid) == "0")
            generator = pcs.get("GES")
            self.generator_status = None if generator in (None, "") else str(generator)
            min_soc = _num(pcs.get("SM"))
            if min_soc is not None:
                self.min_soc = min_soc

        if self.battery_charging_power and self.battery_charging_power > 0:
            self.battery_flow_state = "Charging"
        elif self.battery_power and self.battery_power > 0:
            self.battery_flow_state = "Discharging"
        elif self.battery_power is not None or self.battery_charging_power is not None:
            self.battery_flow_state = "Holding"
        else:
            self.battery_flow_state = None

        if device_time not in (None, ""):
            self.device_time = str(device_time)

    def _apply_grid_flag(self, on_grid: bool) -> None:
        """On-grid at once; Off-grid only after OFF_GRID_CONFIRM_POLLS off-grid polls in a row.

        The PCS sometimes reports off-grid for a single poll while it stays connected; one
        such reading is ignored. With nothing known yet, the first reading is used as is.
        """
        if on_grid:
            self._off_grid_polls = 0
            self.grid_status = "On-grid"
            return
        self._off_grid_polls += 1
        if self.grid_status is None or self._off_grid_polls >= OFF_GRID_CONFIRM_POLLS:
            self.grid_status = "Off-grid"

    def apply_sysmode(self, data: dict[str, Any]) -> None:
        """Update from a getsysmode `data` dict (§8.2)."""
        self.sysmode = dict(data)
        if self.energy_strategy is None:  # otherwise these are stale, see STRATEGY_TO_MODE
            if data.get("mode") not in (None, ""):
                self.system_mode = str(data["mode"])
            self.backup_soc = _num(data.get("backupSOC"))
        if data.get("sellingFirst") not in (None, ""):
            self.selling_first = str(data["sellingFirst"]) == "1"
        if data.get("valleycharge") not in (None, ""):
            self.valley_charge = str(data["valleycharge"]) == "1"
        peak_power = _num(data.get("peakPower"))
        self.peak_power = None if peak_power is None else int(peak_power)
        min_soc = _num(data.get("socMin"))
        if min_soc is not None:
            self.min_soc = min_soc
        area = data.get("area") or data.get("are")
        self.price_area = str(area) if area else None

    def apply_energy_strategy(self, data: dict[str, Any]) -> None:
        """Update from an energyStrategy `data` dict (§8.2a): mode, backup SoC, peak shaving."""
        self.energy_strategy = dict(data)
        if data.get("mode") not in (None, ""):
            self.system_mode = STRATEGY_TO_MODE.get(str(data["mode"]))
        backup_soc = _num(data.get("BUS"))
        if backup_soc is not None:
            self.backup_soc = backup_soc
        if data.get("PS") not in (None, ""):
            self.peak_shaving = str(data["PS"]) == "1"
        psi = data.get("PSI")
        if isinstance(psi, dict):
            limit = _num(psi.get("P"))
            if limit is not None:
                self.peak_shaving_limit = int(limit)
            times = psi.get("PST")
            if isinstance(times, list) and times:
                self.peak_shaving_times = [str(t) for t in times]

    # The storage configuration is what the EMA app shows as capacity, so it wins.
    # deviceInfo also has `capacity`, but the ELT-12 reports 0 there; it is not used.
    _CAPACITY_PRIORITY = ("config_info", "live")

    def _set_capacity(self, source: str, value: Any) -> None:
        capacity = _capacity(value)
        if capacity is None:
            self._capacity_by_source.pop(source, None)
        else:
            self._capacity_by_source[source] = capacity
        self.battery_capacity = next(
            (self._capacity_by_source[key] for key in self._CAPACITY_PRIORITY if key in self._capacity_by_source),
            None,
        )

    def apply_config_info(self, data: dict[str, Any]) -> None:
        """Update from getStorageConfigurationInfo (`capacity`) or storageBasicInfo (`C`)."""
        value = data.get("capacity")
        if _capacity(value) is None:
            value = data.get("C")
        if _capacity(value) is None:
            # Fall back to the per-PCS list; over BLE it may be a single object.
            pcs_list = data.get("pcs_list")
            if isinstance(pcs_list, dict):
                pcs_list = [pcs_list]
            if isinstance(pcs_list, list):
                total = sum(
                    _capacity(item.get("battery_capacity")) or 0.0
                    for item in pcs_list
                    if isinstance(item, dict)
                )
                value = total or None
        self._set_capacity("config_info", value)

    def apply_pcs_version(self, data: dict[str, Any]) -> None:
        """Update from a pcsVersion `data` dict (current and latest firmware, §8.4)."""
        def text(*keys: str) -> str | None:
            for key in keys:
                value = data.get(key)
                if value not in (None, "", "null"):
                    return str(value).strip()
            return None

        self.firmware_installed = text("CV", "current_version")
        self.firmware_latest = text("LV", "latest_version")

    def apply_device_info(self, data: dict[str, Any]) -> None:
        """Update from a deviceInfo `data` dict (§6.2)."""
        device_id = data.get("eid") or data.get("EID") or data.get("deviceId")
        if device_id:
            self.device_id = str(device_id)
        device_type = data.get("devType") or data.get("deviceType")
        self.device_type = None if device_type in (None, "") else str(device_type)
        modules = [str(data[key]).strip() for key in ("moduleVer1", "moduleVer2", "moduleVer3") if data.get(key)]
        if modules:
            self.pcs_firmware_version = "_".join(modules)
        if data.get("dcmVer"):
            self.comm_firmware_version = str(data["dcmVer"])
        self.wifi_ssid = data.get("ssid") or None
        self.wifi_rssi = _num(data.get("rssi"))
        self.wifi_ip = data.get("dcmIP") or None
        cloud = data.get("connetStatus", data.get("connectStatus"))
        self.cloud_connected = None if cloud in (None, "") else str(cloud) == "1"


def _capacity(value: Any) -> float | None:
    """Battery capacity in kWh; 0 or less means the PCS has none configured."""
    number = _num(value)
    return number if number is not None and number > 0 else None


def _num(value: Any) -> float | None:
    """Parse a numeric field; the PCS sends numbers as strings."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
