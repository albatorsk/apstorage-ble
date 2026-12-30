"""Tests for APstorage data models and calculations."""

import importlib.util
from pathlib import Path
import sys


MODULE_PATH = Path(__file__).resolve().parents[1] / "custom_components" / "apstorage_ble" / "models.py"
SPEC = importlib.util.spec_from_file_location("apstorage_models", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
MODELS = importlib.util.module_from_spec(SPEC)
# dataclasses look the module up in sys.modules while the class is created.
sys.modules[SPEC.name] = MODELS
SPEC.loader.exec_module(MODELS)

PCSData = MODELS.PCSData


class TestSignedBatteryPower:
    """Tests for the signed_battery_power property."""

    def test_both_none_returns_none(self) -> None:
        """When both battery_power and battery_charging_power are None, return None."""
        data = PCSData()
        assert data.signed_battery_power is None

    def test_discharging_only(self) -> None:
        """When only discharging (positive power), return the discharging value."""
        data = PCSData(battery_power=1500.0, battery_charging_power=None)
        assert data.signed_battery_power == 1500.0

    def test_charging_only(self) -> None:
        """When only charging power is available, return negative of charging value."""
        data = PCSData(battery_power=None, battery_charging_power=1000.0)
        assert data.signed_battery_power == -1000.0

    def test_discharging_negative_returns_as_is(self) -> None:
        """When battery_power is negative, return it as-is (no subtraction of charging)."""
        data = PCSData(battery_power=-500.0, battery_charging_power=200.0)
        assert data.signed_battery_power == -500.0

    def test_both_positive_discharging_minus_charging(self) -> None:
        """When both are positive, return discharging - charging."""
        data = PCSData(battery_power=2000.0, battery_charging_power=500.0)
        assert data.signed_battery_power == 1500.0

    def test_both_positive_with_charging_greater(self) -> None:
        """When charging > discharging, result is negative."""
        data = PCSData(battery_power=500.0, battery_charging_power=1000.0)
        assert data.signed_battery_power == -500.0

    def test_both_zero(self) -> None:
        """When both are zero, return 0."""
        data = PCSData(battery_power=0.0, battery_charging_power=0.0)
        assert data.signed_battery_power == 0.0

    def test_discharging_zero_charging_positive(self) -> None:
        """When discharging is 0 and charging is positive, return negative charging."""
        data = PCSData(battery_power=0.0, battery_charging_power=300.0)
        assert data.signed_battery_power == -300.0

    def test_decimal_values(self) -> None:
        """Test with decimal values."""
        data = PCSData(battery_power=1234.5, battery_charging_power=678.9)
        assert data.signed_battery_power == 1234.5 - 678.9


class TestFirmwareVersionParts:
    """Tests for firmware version parsing."""

    def test_firmware_version_1(self) -> None:
        """Test extraction of first firmware version part."""
        data = PCSData(pcs_firmware_version="v1_2_3")
        assert data.pcs_firmware_version_1 == "v1"
        assert data.pcs_firmware_version_2 == "2"
        assert data.pcs_firmware_version_3 == "3"

    def test_firmware_version_with_underscores(self) -> None:
        """Test version with multiple underscores."""
        data = PCSData(pcs_firmware_version="1_2_3")
        assert data.pcs_firmware_version_1 == "1"
        assert data.pcs_firmware_version_2 == "2"
        assert data.pcs_firmware_version_3 == "3"

    def test_firmware_version_none(self) -> None:
        """Test with None firmware version."""
        data = PCSData(pcs_firmware_version=None)
        assert data.pcs_firmware_version_1 is None
        assert data.pcs_firmware_version_2 is None
        assert data.pcs_firmware_version_3 is None

    def test_firmware_version_single_part(self) -> None:
        """Test version with only one part."""
        data = PCSData(pcs_firmware_version="v1")
        assert data.pcs_firmware_version_1 == "v1"
        assert data.pcs_firmware_version_2 is None
        assert data.pcs_firmware_version_3 is None

    def test_firmware_version_two_parts(self) -> None:
        """Test version with two parts."""
        data = PCSData(pcs_firmware_version="1_2")
        assert data.pcs_firmware_version_1 == "1"
        assert data.pcs_firmware_version_2 == "2"
        assert data.pcs_firmware_version_3 is None


class TestBatteryCapacity:
    """Capacity: storage config info first; 0 means not configured."""

    def test_zero_is_unknown(self) -> None:
        data = PCSData()
        data.apply_device_info({"capacity": "0"})
        data.apply_last_data({"Capacity": "0"})
        assert data.battery_capacity is None

    def test_config_info_wins(self) -> None:
        data = PCSData()
        data.apply_last_data({"Capacity": "5.8"})
        assert data.battery_capacity == 5.8
        data.apply_config_info({"capacity": "20"})
        assert data.battery_capacity == 20

    def test_short_key_and_pcs_list(self) -> None:
        data = PCSData()
        data.apply_config_info({"C": "10.24"})
        assert data.battery_capacity == 10.24
        data.apply_config_info({"capacity": "0", "pcs_list": {"battery_capacity": "15.36"}})
        assert data.battery_capacity == 15.36
        data.apply_config_info({"pcs_list": [{"battery_capacity": "10"}, {"battery_capacity": "10"}]})
        assert data.battery_capacity == 20

    def test_device_info_capacity_is_ignored(self) -> None:
        # The ELT-12 reports capacity 0 in deviceInfo; only the storage configuration counts.
        data = PCSData()
        data.apply_device_info({"capacity": "12"})
        assert data.battery_capacity is None
        data.apply_config_info({"capacity": "20.48", "model": "6"})  # real ELT-12 reply
        assert data.battery_capacity == 20.48
        data.apply_device_info({"capacity": "0"})
        assert data.battery_capacity == 20.48


class TestPcsVersion:
    """pcsVersion: current and latest firmware, long or short keys."""

    def test_long_and_short_keys(self) -> None:
        data = PCSData()
        data.apply_pcs_version({"current_version": "1.1.8.12", "latest_version": "1.1.9.0"})
        assert (data.firmware_installed, data.firmware_latest) == ("1.1.8.12", "1.1.9.0")
        data.apply_pcs_version({"CV": "2.0", "LV": ""})
        assert (data.firmware_installed, data.firmware_latest) == ("2.0", None)


class TestGridStatusDebounce:
    """Off-grid only after two off-grid polls in a row; On-grid at once."""

    @staticmethod
    def _poll(data: "PCSData", gs: str) -> str | None:
        data.apply_last_data({"ABD": [{"ABID": "B05000000000", "GS": gs}]})
        return data.grid_status

    def test_single_off_grid_reading_is_ignored(self) -> None:
        data = PCSData()
        assert self._poll(data, "0") == "On-grid"
        assert self._poll(data, "1") == "On-grid"
        assert self._poll(data, "0") == "On-grid"
        assert self._poll(data, "1") == "On-grid"  # the count started over

    def test_two_in_a_row_switch_to_off_grid_and_back_at_once(self) -> None:
        data = PCSData()
        self._poll(data, "0")
        self._poll(data, "2")
        assert self._poll(data, "2") == "Off-grid"
        assert self._poll(data, "2") == "Off-grid"
        assert self._poll(data, "0") == "On-grid"

    def test_first_reading_is_used_as_is(self) -> None:
        assert self._poll(PCSData(), "1") == "Off-grid"

    def test_missing_flag_keeps_the_count(self) -> None:
        data = PCSData()
        self._poll(data, "0")
        self._poll(data, "1")
        data.apply_last_data({"ABD": [{"ABID": "B05000000000"}]})  # no GS in this reply
        assert data.grid_status == "On-grid"
        assert self._poll(data, "1") == "Off-grid"


class TestSystemModeSource:
    """System mode comes from getsysmode; the live MODE only stands in before that."""

    def test_live_mode_does_not_override_sysmode(self) -> None:
        # Real ELT-12 in AI Mode: live MODE "1" while getsysmode says "6".
        data = PCSData()
        data.apply_last_data({"MODE": "1"})
        data.apply_sysmode({"mode": "6"})
        assert data.system_mode == "6"
        data.apply_last_data({"MODE": "1"})  # a poll whose getsysmode read failed
        assert data.system_mode == "6" and data.live_mode == "1"

    def test_live_mode_before_first_sysmode(self) -> None:
        data = PCSData()
        data.apply_last_data({"MODE": "3"})
        assert data.system_mode == "3"

    def test_ambiguous_live_mode_is_not_used(self) -> None:
        # "1" is Self-Consumption in getsysmode but AI in energyStrategy; "2" differs too.
        for mode in ("1", "2"):
            data = PCSData()
            data.apply_last_data({"MODE": mode})
            assert data.system_mode is None and data.live_mode == mode

    def test_energy_strategy_wins_over_sysmode(self) -> None:
        # GitHub issue 2: setsysmode stored mode 3, but the PCS kept running strategy mode 2.
        data = PCSData()
        data.apply_sysmode({"mode": "3", "backupSOC": "20"})
        assert data.system_mode == "3"
        data.apply_energy_strategy({"mode": "2", "BUS": "35"})
        assert data.system_mode == "1" and data.backup_soc == 35
        data.apply_sysmode({"mode": "3", "backupSOC": "20", "area": "NL"})
        data.apply_last_data({"MODE": "2"})
        assert data.system_mode == "1" and data.backup_soc == 35
        assert data.price_area == "NL"

    def test_strategy_mode_numbers(self) -> None:
        data = PCSData()
        for strategy, mode in (("1", "6"), ("2", "1"), ("3", "3"), ("4", "4"), ("9", None)):
            data.apply_energy_strategy({"mode": strategy})
            assert data.system_mode == mode
