"""Comprehensive audit regression tests for real-world Roborock & dock vacuum lifecycles.

Covers every defect discovered in the full v1.3.0 audit:
1. Pre-clean, mid-clean, and post-clean Roborock 'washing_the_mop' accounting
2. Stale previous-run cleaning_area wraparound elimination
3. Dual-sensor false-reset prevention
4. Transient 'unavailable' / 'unknown' resilience
5. Roborock dock_error enum specificity (cleaning_tank_full_or_blocked, duct_blockage, etc.)
6. water_box_attached exclusion in discovery and runtime safeguard in coordinator
7. Hybrid hardware OR predicted threshold alerts without prediction-triggered auto-resets
8. Imperial ft² -> m² automatic area conversion
9. Home Assistant restart recovery mid-clean with cumulative area sensor
10. Manual refill/empty without distorting learned rates + mid-clean continuation
11. Dry vacuum-only area exclusion from pending calibration area
12. Dock-scale defaults and fast early EWMA convergence
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch
import pytest

from custom_components.vacuum_water_level.const import (
    CONF_AREA_ENTITY,
    CONF_CLEANING_ENTITY,
    CONF_CLEAN_TANK_CAPACITY,
    CONF_CLEAN_WATER_SENSOR,
    CONF_DIRTY_TANK_CAPACITY,
    CONF_DIRTY_WATER_SENSOR,
    CONF_DOCK_ERROR_ENTITY,
    CONF_MOP_INTENSITY_ENTITY,
    CONF_MOP_MODE_ENTITY,
    CONF_STATUS_ENTITY,
    CONF_VACUUM_ENTITY,
    CONF_WASTE_FULL_THRESHOLD,
    CONF_WATER_LOW_THRESHOLD,
    DEFAULT_DOCK_BASE_ML_PER_M2,
    DEFAULT_DOCK_WASH_VOLUME_ML,
    DEFAULT_DOCK_WASTE_RATIO,
)
from custom_components.vacuum_water_level.coordinator import VacuumWaterLevelCoordinator
from custom_components.vacuum_water_level.detection import (
    detect_mop_washing,
    parse_clean_water_sensor,
    parse_dirty_water_sensor,
    parse_dock_error_clean,
    parse_dock_error_dirty,
)
from custom_components.vacuum_water_level.discovery import (
    discover_companion_entities,
    get_area_m2_state,
)
from custom_components.vacuum_water_level.storage import VacuumWaterStorage


class _FakeState:
    """Minimal HA State object for realistic coordinator simulation."""

    def __init__(self, entity_id: str, state: str, attributes: dict | None = None):
        self.entity_id = entity_id
        self.state = state
        self.attributes = attributes or {}
        self.name = entity_id


def _build_roborock_env(
    clean_cap: int = 4000,
    dirty_cap: int = 3500,
    clean_water_sensor: str | None = "binary_sensor.roborock_qrevo_water_shortage",
    dirty_water_sensor: str | None = None,
):
    """Build a realistic Roborock HA coordinator with an in-memory state bus."""
    states: dict[str, _FakeState] = {}

    hass = MagicMock()
    hass.states.get.side_effect = lambda eid: states.get(eid)
    hass.data = {}

    entry = MagicMock()
    entry.entry_id = "roborock_qrevo_entry"
    entry.data = {
        CONF_VACUUM_ENTITY: "vacuum.roborock_qrevo",
        CONF_CLEAN_TANK_CAPACITY: clean_cap,
        CONF_DIRTY_TANK_CAPACITY: dirty_cap,
        CONF_WATER_LOW_THRESHOLD: 15,
        CONF_WASTE_FULL_THRESHOLD: 85,
    }
    entry.options = {
        CONF_CLEANING_ENTITY: "binary_sensor.roborock_qrevo_cleaning",
        CONF_AREA_ENTITY: "sensor.roborock_qrevo_cleaning_area",
        CONF_STATUS_ENTITY: "sensor.roborock_qrevo_status",
        CONF_MOP_MODE_ENTITY: "select.roborock_qrevo_mop_mode",
        CONF_MOP_INTENSITY_ENTITY: "select.roborock_qrevo_mop_intensity",
        CONF_DOCK_ERROR_ENTITY: "sensor.roborock_qrevo_dock_error",
    }
    if clean_water_sensor is not None:
        entry.options[CONF_CLEAN_WATER_SENSOR] = clean_water_sensor
    if dirty_water_sensor is not None:
        entry.options[CONF_DIRTY_WATER_SENSOR] = dirty_water_sensor

    storage = VacuumWaterStorage(hass, entry.entry_id)
    storage._data = storage._default_data()

    with patch(
        "custom_components.vacuum_water_level.coordinator.async_track_state_change_event",
        return_value=MagicMock(),
    ):
        coord = VacuumWaterLevelCoordinator(hass, entry, storage)
    coord.async_set_updated_data = MagicMock()

    def set_states(**updates):
        for eid, val in updates.items():
            if isinstance(val, tuple):
                st_val, attrs = val
                states[eid] = _FakeState(eid, st_val, attrs)
            else:
                states[eid] = _FakeState(eid, val)

    def fire_event(entity_id: str):
        ev = MagicMock()
        ev.data = {"new_state": states.get(entity_id), "old_state": None}
        coord._on_state_change(ev)

    return coord, set_states, fire_event, states


class TestRoborockMopWashingAndAreaLifecycle:
    """End-to-end tests of Roborock mopping, washing, and area counter resets."""

    def test_roborock_washing_keywords_and_exclusions(self):
        """Official Roborock washing states detected; transit/drying excluded."""
        assert detect_mop_washing("washing_the_mop", "docked") is True
        assert detect_mop_washing("washing_the_mop_2", "docked") is True
        assert detect_mop_washing("going_to_wash_the_mop", "returning") is False
        assert detect_mop_washing("drying", "docked") is False
        assert detect_mop_washing("charging", "docked") is False
        assert detect_mop_washing("unavailable", "unknown") is False

    def test_full_roborock_run_with_pre_mid_post_wash_and_stale_area_reset(self):
        """Simulate a full real-world Roborock run including stale area wraparound."""
        coord, set_states, fire_event, _ = _build_roborock_env(4000, 3500)

        # Verify dock-scale initial defaults applied for 4,000 mL tank
        assert coord.water_model.base_consumption_rate == DEFAULT_DOCK_BASE_ML_PER_M2
        assert coord.water_model.learned_wash_volume_ml == DEFAULT_DOCK_WASH_VOLUME_ML
        assert coord.waste_model.waste_ratio == DEFAULT_DOCK_WASTE_RATIO

        # Initial docked state holding stale previous run's area = 45.0 m²
        set_states(**{
            "vacuum.roborock_qrevo": "docked",
            "binary_sensor.roborock_qrevo_cleaning": "off",
            "sensor.roborock_qrevo_cleaning_area": ("45.0", {"unit_of_measurement": "m²"}),
            "sensor.roborock_qrevo_status": "charging",
            "select.roborock_qrevo_mop_mode": "standard",
            "select.roborock_qrevo_mop_intensity": "moderate",
            "sensor.roborock_qrevo_dock_error": "ok",
            "binary_sensor.roborock_qrevo_water_shortage": "off",
        })
        fire_event("sensor.roborock_qrevo_status")
        assert coord.get_water_remaining_ml() == 4000.0
        assert coord.get_water_remaining_pct() == 100.0

        # 1. Pre-clean mop wash (while is_cleaning is still False!)
        set_states(**{"sensor.roborock_qrevo_status": "washing_the_mop"})
        fire_event("sensor.roborock_qrevo_status")
        assert coord.state.wash_count == 1
        assert coord._get_current_clean_used() == pytest.approx(150.0)

        # 2. Cleaning starts while cleaning_area still holds stale 45.0 m²
        set_states(**{
            "vacuum.roborock_qrevo": "cleaning",
            "binary_sensor.roborock_qrevo_cleaning": "on",
            "sensor.roborock_qrevo_status": "cleaning",
        })
        fire_event("binary_sensor.roborock_qrevo_cleaning")
        # Stale 45 m² must NOT be counted as new usage!
        assert coord._get_current_clean_used() == pytest.approx(150.0)

        # 3. Roborock resets cleaning_area to 0.0 and climbs past 45.0 -> 60.0 m²!
        for area_val in ["0.0", "15.0", "45.0", "50.0", "60.0"]:
            set_states(**{
                "sensor.roborock_qrevo_cleaning_area": (area_val, {"unit_of_measurement": "m²"})
            })
            fire_event("sensor.roborock_qrevo_cleaning_area")

        # Exact expected clean water: 150 mL (1 wash) + 60 m² * 4.0 mL/m² = 390.0 mL
        assert coord._get_current_clean_used() == pytest.approx(390.0)
        assert coord.get_water_remaining_ml() == pytest.approx(3610.0)
        assert coord.get_water_remaining_pct() == pytest.approx(round(3610.0 / 4000.0 * 100.0, 1))

        # 4. Mid-clean mop wash: going_to_wash_the_mop (0 wash) -> washing_the_mop (+1 wash)
        set_states(**{
            "vacuum.roborock_qrevo": "returning",
            "binary_sensor.roborock_qrevo_cleaning": "off",
            "sensor.roborock_qrevo_status": "going_to_wash_the_mop",
        })
        fire_event("sensor.roborock_qrevo_status")
        assert coord.state.wash_count == 1  # Not yet washing!

        set_states(**{
            "vacuum.roborock_qrevo": "docked",
            "sensor.roborock_qrevo_status": "washing_the_mop",
        })
        fire_event("sensor.roborock_qrevo_status")
        assert coord.state.wash_count == 2
        assert coord._get_current_clean_used() == pytest.approx(540.0)  # 390 + 150

        # 5. Resume cleaning: 60.0 -> 80.0 m² (+20 m² * 4.0 = +80 mL)
        set_states(**{
            "vacuum.roborock_qrevo": "cleaning",
            "binary_sensor.roborock_qrevo_cleaning": "on",
            "sensor.roborock_qrevo_status": "cleaning",
        })
        fire_event("binary_sensor.roborock_qrevo_cleaning")
        set_states(**{
            "sensor.roborock_qrevo_cleaning_area": ("80.0", {"unit_of_measurement": "m²"})
        })
        fire_event("sensor.roborock_qrevo_cleaning_area")
        assert coord._get_current_clean_used() == pytest.approx(620.0)

        # 6. Finish & post-clean mop wash -> drying -> charging
        set_states(**{
            "vacuum.roborock_qrevo": "docked",
            "binary_sensor.roborock_qrevo_cleaning": "off",
            "sensor.roborock_qrevo_status": "washing_the_mop",
        })
        fire_event("sensor.roborock_qrevo_status")
        assert coord.state.wash_count == 3
        assert coord._get_current_clean_used() == pytest.approx(770.0)  # 620 + 150
        assert coord._get_current_waste_collected() == pytest.approx(770.0 * 0.75)

        set_states(**{"sensor.roborock_qrevo_status": "drying"})
        fire_event("sensor.roborock_qrevo_status")
        assert coord.state.wash_count == 3  # Drying is not a wash

    def test_imperial_sq_ft_area_auto_converts_to_m2(self):
        """Area sensors reporting ft² must be converted to m² automatically."""
        st = _FakeState("sensor.vac_area", "538.1955", {"unit_of_measurement": "ft²"})
        m2 = get_area_m2_state(st)
        assert m2 == pytest.approx(50.0, abs=0.05)


class TestRoborockResetAndSafetySafeguards:
    """Tests preventing unexpected resets, dual-sensor conflicts, and unavailable glitches."""

    def test_dual_sensor_no_false_reset_while_dock_error_still_water_empty(self):
        """water_shortage=off must NOT reset tank while dock_error=water_empty."""
        coord, set_states, fire_event, _ = _build_roborock_env(4000, 3500)
        coord.state.water_used_since_refill_ml = 3200.0
        coord.water_model.pending_area_m2 = 200.0
        coord.water_model.pending_usage_ml = 3200.0

        set_states(**{
            "vacuum.roborock_qrevo": "docked",
            "binary_sensor.roborock_qrevo_cleaning": "off",
            "sensor.roborock_qrevo_status": "charging",
            "sensor.roborock_qrevo_dock_error": "water_empty",
            "binary_sensor.roborock_qrevo_water_shortage": "off",
        })
        # Tick 1: dock_error triggers water_empty -> latches hardware warning
        fire_event("sensor.roborock_qrevo_dock_error")
        assert coord.state.clean_warning_latched is True
        assert coord.state.water_used_since_refill_ml == 3200.0

        # Tick 2 & 3: another entity updates while dock_error is STILL water_empty
        fire_event("sensor.roborock_qrevo_status")
        fire_event("vacuum.roborock_qrevo")
        assert coord.state.clean_warning_latched is True
        assert coord.state.water_used_since_refill_ml == 3200.0  # Must NOT false-reset!

        # Tick 4: transient cloud blip makes dock_error unavailable -> must NOT reset!
        set_states(**{"sensor.roborock_qrevo_dock_error": "unavailable"})
        fire_event("sensor.roborock_qrevo_dock_error")
        assert coord.state.clean_warning_latched is True
        assert coord.state.water_used_since_refill_ml == 3200.0

        # Tick 5: user refills tank -> dock_error returns to 'ok' -> resets & calibrates!
        set_states(**{"sensor.roborock_qrevo_dock_error": "ok"})
        fire_event("sensor.roborock_qrevo_dock_error")
        assert coord.state.clean_warning_latched is False
        assert coord.state.water_used_since_refill_ml == 0.0
        assert coord.get_water_remaining_ml() == 4000.0
        assert coord.get_water_remaining_pct() == 100.0
        assert coord.water_model.cycles_observed == 1

    def test_roborock_non_tank_dock_errors_never_trigger_water_resets(self):
        """cleaning_tank_full_or_blocked, duct_blockage, no_dustbin, dirty_tank_latch_open."""
        for err in (
            "cleaning_tank_full_or_blocked",
            "duct_blockage",
            "no_dustbin",
            "dirty_tank_latch_open",
        ):
            assert parse_dock_error_clean(err) is False, f"False clean match on {err}"
            assert parse_dock_error_dirty(err) is False, f"False dirty match on {err}"

        # True Roborock clean & dirty errors still match accurately
        assert parse_dock_error_clean("water_empty") is True
        assert parse_dock_error_dirty("water_empty") is False
        assert parse_dock_error_dirty("waste_water_tank_full") is True
        assert parse_dock_error_clean("waste_water_tank_full") is False

        # Unavailable/unknown return None (never False)
        assert parse_dock_error_clean("unavailable") is None
        assert parse_dock_error_clean("unknown") is None
        assert parse_dock_error_dirty("unavailable") is None
        assert parse_clean_water_sensor("unavailable") is None
        assert parse_dirty_water_sensor("unknown") is None

    def test_string_water_sensors_parsed_correctly(self):
        """Verify string sensor values work for clean/dirty water sensors."""
        assert parse_clean_water_sensor("water_empty") is True
        assert parse_clean_water_sensor("empty") is True
        assert parse_clean_water_sensor("ok") is False
        assert parse_clean_water_sensor("full") is False

        assert parse_dirty_water_sensor("waste_water_tank_full") is True
        assert parse_dirty_water_sensor("full") is True
        assert parse_dirty_water_sensor("empty") is False
        assert parse_dirty_water_sensor("ok") is False

    def test_water_box_attached_ignored_in_coordinator_and_discovery(self, mock_hass):
        """water_box_attached must never be selected by discovery or lock Water Low ON."""
        # 1. Discovery test
        mock_hass.states.async_all = MagicMock(return_value=[])
        mock_ent_reg = MagicMock()
        mock_ent_reg.async_get.return_value = None

        def _ent(domain, slug, name):
            e = MagicMock()
            e.entity_id = f"{domain}.{slug}"
            e.name = name
            e.original_name = name
            e.device_id = "dev1"
            return e

        mock_ent_reg.entities.values.return_value = [
            _ent("binary_sensor", "roborock_qrevo_water_box_attached", "Water Box Attached"),
            _ent("binary_sensor", "roborock_qrevo_water_shortage", "Water Shortage"),
            _ent("sensor", "roborock_qrevo_cleaning_time", "Cleaning Time"),
            _ent("binary_sensor", "roborock_qrevo_cleaning", "Cleaning"),
            _ent("sensor", "roborock_qrevo_total_cleaning_area", "Total Cleaning Area"),
            _ent("sensor", "roborock_qrevo_cleaning_area", "Cleaning Area"),
            _ent("sensor", "roborock_qrevo_dock_error", "Dock Error"),
        ]

        with patch(
            "homeassistant.helpers.entity_registry.async_get",
            return_value=mock_ent_reg,
        ):
            found = discover_companion_entities(mock_hass, "vacuum.roborock_qrevo")

        assert found["clean_water"].entity_id == "binary_sensor.roborock_qrevo_water_shortage"
        assert found["cleaning"].entity_id == "binary_sensor.roborock_qrevo_cleaning"
        assert found["area"].entity_id == "sensor.roborock_qrevo_cleaning_area"
        assert found["dock_error"].entity_id == "sensor.roborock_qrevo_dock_error"

        # 2. Legacy config safeguard: coordinator ignores water_box_attached = 'on'
        coord, set_states, fire_event, _ = _build_roborock_env(
            4000, 3500, clean_water_sensor="binary_sensor.roborock_qrevo_water_box_attached"
        )
        set_states(**{
            "binary_sensor.roborock_qrevo_water_box_attached": "on",
            "sensor.roborock_qrevo_dock_error": "ok",
        })
        fire_event("binary_sensor.roborock_qrevo_water_box_attached")
        is_low, _ = coord.get_water_low()
        assert is_low is False
        assert coord.state.clean_warning_latched is False

    def test_hybrid_alert_fires_on_prediction_without_false_auto_reset(self):
        """Crossing predicted threshold turns Water Low ON even when dock_error=ok, without resetting tank."""
        coord, set_states, fire_event, _ = _build_roborock_env(4000, 3500)
        coord.state.water_used_since_refill_ml = 3600.0  # 10% remaining (<= 15% threshold)

        set_states(**{
            "sensor.roborock_qrevo_dock_error": "ok",
            "binary_sensor.roborock_qrevo_water_shortage": "off",
            "sensor.roborock_qrevo_status": "charging",
        })
        fire_event("sensor.roborock_qrevo_status")
        fire_event("sensor.roborock_qrevo_dock_error")

        is_low, source = coord.get_water_low()
        assert is_low is True
        assert source == "prediction_model"
        # Hardware latch MUST remain False so tank does NOT auto-reset!
        assert coord.state.clean_warning_latched is False
        assert coord.state.water_used_since_refill_ml == 3600.0

    def test_manual_refill_half_full_resets_cleanly_without_distorting_model(self):
        """Manual top-off resets counters without calibrating against a fake full cycle."""
        coord, set_states, fire_event, _ = _build_roborock_env(4000, 3500)
        initial_rate = coord.water_model.base_consumption_rate
        coord.state.water_used_since_refill_ml = 1200.0
        coord.water_model.pending_area_m2 = 100.0
        coord.water_model.pending_usage_ml = 1200.0

        set_states(**{"sensor.roborock_qrevo_dock_error": "ok"})
        coord.manual_refill()

        assert coord.state.water_used_since_refill_ml == 0.0
        assert coord.get_water_remaining_ml() == 4000.0
        assert coord.get_water_remaining_pct() == 100.0
        assert coord.water_model.cycles_observed == 0
        assert coord.water_model.base_consumption_rate == initial_rate

    def test_ha_restart_mid_clean_with_cumulative_area_no_spike(self):
        """Persisted session_last_area prevents lifetime total_cleaning_area dump on HA restart."""
        coord, set_states, fire_event, _ = _build_roborock_env(4000, 3500)
        coord.state.cleaning_in_progress = True
        coord.state.session_last_area = 2500.0  # Restored from storage
        coord.state.water_used_since_refill_ml = 200.0

        set_states(**{
            "vacuum.roborock_qrevo": "cleaning",
            "binary_sensor.roborock_qrevo_cleaning": "on",
            "sensor.roborock_qrevo_cleaning_area": ("2520.0", {"unit_of_measurement": "m²"}),
            "select.roborock_qrevo_mop_mode": "standard",
            "select.roborock_qrevo_mop_intensity": "moderate",
        })
        fire_event("sensor.roborock_qrevo_cleaning_area")

        # Only +20 m² * 4.0 mL/m² = +80 mL added (total 280 mL, NOT 10,000 mL!)
        assert coord.state.water_used_since_refill_ml == pytest.approx(280.0)

    def test_dry_vacuum_only_does_not_pollute_pending_area(self):
        """Dry vacuuming records 0 mL and must not dilute pending_area_m2."""
        coord, set_states, fire_event, _ = _build_roborock_env(4000, 3500)
        set_states(**{
            "vacuum.roborock_qrevo": "cleaning",
            "binary_sensor.roborock_qrevo_cleaning": "on",
            "sensor.roborock_qrevo_cleaning_area": ("0.0", {"unit_of_measurement": "m²"}),
            "select.roborock_qrevo_mop_mode": "standard",
            "select.roborock_qrevo_mop_intensity": "off",
        })
        fire_event("binary_sensor.roborock_qrevo_cleaning")

        set_states(**{
            "sensor.roborock_qrevo_cleaning_area": ("100.0", {"unit_of_measurement": "m²"})
        })
        fire_event("sensor.roborock_qrevo_cleaning_area")

        assert coord.state.water_used_since_refill_ml == 0.0
        assert coord.water_model.pending_area_m2 == 0.0
